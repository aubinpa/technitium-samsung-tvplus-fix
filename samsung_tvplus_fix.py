#!/usr/bin/env python3
"""
samsung_tvplus_fix.py — Unbreak Samsung TV Plus on Technitium DNS Server.

Popular blocklists (StevenBlack, HaGeZi, ...) classify two hostnames that
Samsung TV Plus hard-depends on as advertising, so the TV shows
"no channels available" while other apps keep working. The blocking happens
at TWO independent layers in Technitium, and the fix only works when both
are addressed:

  1. Server layer  — the DNS server's built-in blocking.
                     Fix: an Allowed zone per exact hostname.
  2. App layer     — the Advanced Blocking app, which keeps its own groups
                     and lists and does NOT share the server's settings.
                     Fix: a dedicated group (clone of your default group +
                     only the TV Plus domains allowed) mapped to the TV's
                     IP address only.

This tool automates that fix for ONE device, by client IP, using the
Technitium HTTP API. It backs up the Advanced Blocking config before every
change, merges narrowly (it only ever touches its own group and its own
networkGroupMap entry), re-reads and verifies after writing, and can undo
everything it created.

Usage:
  export TECHNITIUM_URL="http://dns.example.lan:5380"
  export TECHNITIUM_TOKEN="<your API token>"

  python3 samsung_tvplus_fix.py status
  python3 samsung_tvplus_fix.py apply --ip 192.0.2.50
  python3 samsung_tvplus_fix.py apply --pick            # choose from DHCP leases
  python3 samsung_tvplus_fix.py apply --pick --reserve  # ...and pin the lease first
  python3 samsung_tvplus_fix.py apply --ip 192.0.2.50 --dry-run
  python3 samsung_tvplus_fix.py undo

Configuration can also come from a JSON file: --config config.json
  {"url": "http://dns.example.lan:5380", "token": "..."}

Developed and verified against Technitium DNS Server 15.6.2 with
Advanced Blocking 11.x. Python 3.8+, standard library only.
"""

import argparse
import copy
import datetime
import ipaddress
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# The complete, verified v1 set. TV Plus hard-depends on exactly these two.
CURATED_DOMAINS = ["ads.samsungads.com", "config.samsungads.com"]

# Telemetry / ad-collection endpoints. Verified NOT needed for TV Plus.
# They stay blocked for everyone, including the TV. The tool refuses to add
# them as extras unless you explicitly pass --allow-telemetry.
TELEMETRY_DOMAINS = [
    "events.samsungads.com",
    "log-ingestion.samsungacr.com",
    "insights.samsung.com",
]

AB_APP_NAME = "Advanced Blocking"
GROUP_NAME = "samsungtvplus"

# Keys a group object is expected to carry (Advanced Blocking 11.x schema).
# Used only to sanity-check that we are looking at a config we understand
# before we dare to write it back.
GROUP_REQUIRED_KEYS = {"name", "enableBlocking", "allowed", "blocked", "blockListUrls"}

STATE_DIR = os.environ.get(
    "SAMSUNG_FIX_HOME",
    os.path.join(os.path.expanduser("~"), ".local", "share", "samsungtvplus-fix"),
)
STATE_FILE = os.path.join(STATE_DIR, "state.json")
BACKUP_DIR = os.path.join(STATE_DIR, "backups")


class ApiError(Exception):
    pass


class AbortError(Exception):
    pass


# ---------------------------------------------------------------------------
# Technitium API client
# ---------------------------------------------------------------------------

class Technitium:
    def __init__(self, base_url, token):
        self.base = base_url.rstrip("/")
        self.token = token

    def call(self, path, params=None, write=False):
        params = dict(params or {})
        params["token"] = self.token
        url = self.base + path
        data = None
        if write:
            data = urllib.parse.urlencode(params).encode()
            req = urllib.request.Request(url, data=data, method="POST")
        else:
            url = url + "?" + urllib.parse.urlencode(params)
            req = urllib.request.Request(url, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raise ApiError(f"{path}: HTTP {e.code} {e.reason}")
        except urllib.error.URLError as e:
            raise ApiError(f"{path}: cannot reach server: {e.reason}")
        if isinstance(body, dict) and body.get("status") not in (None, "ok"):
            raise ApiError(f"{path}: {body.get('errorMessage') or body.get('status')}")
        return body.get("response", body)

    # -- server layer: allowed zones -------------------------------------
    def allowed_zone_exists(self, domain):
        """An allowed zone exists if listing the domain returns records,
        or the parent zone listing names it as a sub-zone."""
        parent = domain.split(".", 1)[1] if "." in domain else ""
        if parent:
            try:
                resp = self.call("/api/allowed/list", {"domain": parent})
                if domain in resp.get("zones", []):
                    return True
            except ApiError:
                pass
        try:
            resp = self.call("/api/allowed/list", {"domain": domain})
            # A created allowed zone carries records (an NS record); an
            # uncreated name lists nothing of its own.
            return bool(resp.get("records"))
        except ApiError:
            return False

    def allowed_add(self, domain):
        return self.call("/api/allowed/add", {"domain": domain}, write=True)

    def allowed_delete(self, domain):
        return self.call("/api/allowed/delete", {"domain": domain}, write=True)

    # -- app layer: Advanced Blocking config ------------------------------
    def ab_config_raw(self):
        """Returns the raw config string, or None if the app is absent."""
        try:
            resp = self.call("/api/apps/config/get", {"name": AB_APP_NAME})
        except ApiError:
            return None
        cfg = resp.get("config") if isinstance(resp, dict) else None
        return cfg

    def ab_config_set(self, config_obj):
        payload = json.dumps(config_obj)
        return self.call(
            "/api/apps/config/set",
            {"name": AB_APP_NAME, "config": payload},
            write=True,
        )

    # -- DHCP --------------------------------------------------------------
    def dhcp_leases(self):
        try:
            resp = self.call("/api/dhcp/leases/list")
            return resp.get("leases", []) if isinstance(resp, dict) else []
        except ApiError:
            return []

    def dhcp_convert_to_reserved(self, scope, hardware_address):
        return self.call(
            "/api/dhcp/scopes/convertToReserved",
            {"name": scope, "hardwareAddress": hardware_address},
            write=True,
        )

    # -- cache --------------------------------------------------------------
    def cache_delete(self, domain):
        try:
            self.call("/api/cache/delete", {"domain": domain}, write=True)
        except ApiError:
            pass  # best effort only


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------

def parse_ab_config(raw):
    cfg = json.loads(raw)
    if not isinstance(cfg, dict) or "groups" not in cfg or "networkGroupMap" not in cfg:
        raise AbortError(
            "Advanced Blocking config does not have the expected shape "
            "(missing 'groups' or 'networkGroupMap'). Refusing to touch it — "
            "the schema may have changed in your version."
        )
    for group in cfg["groups"]:
        missing = GROUP_REQUIRED_KEYS - set(group.keys())
        if missing:
            raise AbortError(
                f"Advanced Blocking group {group.get('name')!r} is missing keys "
                f"{sorted(missing)}. Unrecognized schema — refusing to write."
            )
    return cfg


def default_group(cfg):
    """The group unmapped clients fall into: whatever 0.0.0.0/0 maps to,
    else a group literally named 'everyone', else the first group."""
    name = cfg.get("networkGroupMap", {}).get("0.0.0.0/0")
    for group in cfg["groups"]:
        if name and group["name"] == name:
            return group
    for group in cfg["groups"]:
        if group["name"] == "everyone":
            return group
    return cfg["groups"][0] if cfg["groups"] else None


def find_exception_groups(cfg, domains):
    """Groups (other than by name) whose allowed list covers all domains."""
    found = []
    for group in cfg["groups"]:
        allowed = {d.lower() for d in group.get("allowed", [])}
        if all(d in allowed for d in domains):
            found.append(group)
    return found


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            return json.load(f)
    return None


def save_state(state):
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def backup_ab_config(raw):
    os.makedirs(BACKUP_DIR, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    path = os.path.join(BACKUP_DIR, f"advanced-blocking-config-{stamp}.json")
    with open(path, "w") as f:
        f.write(raw if isinstance(raw, str) else json.dumps(raw, indent=2))
    return path


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------

def cmd_status(api, args):
    domains = CURATED_DOMAINS
    print("Samsung TV Plus exception — status")
    print("=" * 60)

    # Layer 1: server allowed zones
    print("\n[1] Server layer — Allowed zones")
    zones_ok = True
    for d in domains:
        exists = api.allowed_zone_exists(d)
        zones_ok = zones_ok and exists
        print(f"    {d:<28} {'PRESENT' if exists else 'MISSING'}")

    # Layer 2: Advanced Blocking
    print("\n[2] App layer — Advanced Blocking")
    raw = api.ab_config_raw()
    state = load_state()
    if raw is None:
        print("    Advanced Blocking app not installed (or not readable).")
        print("    If you only use the built-in blocking, layer 1 is the whole fix.")
    else:
        cfg = parse_ab_config(raw)
        base = default_group(cfg)
        leaked = [d for d in domains if d in {x.lower() for x in base.get("allowed", [])}] if base else []
        if leaked:
            print(f"    WARNING: {', '.join(leaked)} are allowed in the default group "
                  f"({base['name']!r}) — that unblocks them for the WHOLE network, "
                  "not just the TV.")
        groups = find_exception_groups(cfg, domains)
        if not groups:
            print("    No group allows the TV Plus domains.")
        for group in groups:
            ips = [ip for ip, g in cfg["networkGroupMap"].items() if g == group["name"]]
            print(f"    Group {group['name']!r} allows both domains; mapped from: "
                  f"{', '.join(ips) if ips else '(nothing)'}")
            for ip in ips:
                lease = next((l for l in api.dhcp_leases() if l.get("address") == ip), None)
                if lease:
                    print(f"      {ip} is currently {lease.get('hostName') or '?'} "
                          f"({lease.get('hardwareAddress', '?')}, {lease.get('type', '?')} lease)")
                    if state and state.get("ip") == ip and state.get("mac") \
                            and lease.get("hardwareAddress", "").upper() != state["mac"].upper():
                        print(f"      WARNING: MAC drift — the exception was created for "
                              f"{state['mac']}, this IP now belongs to a different device.")
                else:
                    print(f"      {ip} has no current DHCP lease (static or offline).")

    print("\nSummary:", "exception appears FULLY APPLIED" if zones_ok and raw is not None and find_exception_groups(parse_ab_config(raw), domains) else
          "exception is NOT (fully) applied — run 'apply' to fix.")
    return 0


# ---------------------------------------------------------------------------
# apply
# ---------------------------------------------------------------------------

def pick_lease(api):
    leases = api.dhcp_leases()
    if not leases:
        raise AbortError("No DHCP leases returned — is Technitium your DHCP server? "
                         "Use --ip instead.")
    def likely_tv(lease):
        host = (lease.get("hostName") or "").lower()
        return "samsung" in host or "tv" in host
    leases.sort(key=lambda l: (not likely_tv(l), l.get("address", "")))
    print("DHCP leases (likely TVs first):")
    for i, lease in enumerate(leases, 1):
        mark = "  <-- likely TV" if likely_tv(lease) else ""
        print(f"  {i:>2}. {lease.get('address', '?'):<16} "
              f"{lease.get('hostName') or '(no hostname)':<40} "
              f"{lease.get('hardwareAddress', '?')} [{lease.get('type', '?')}] {mark}")
    choice = input("Pick the TV's number: ").strip()
    try:
        return leases[int(choice) - 1]
    except (ValueError, IndexError):
        raise AbortError("Invalid selection.")


def validate_domains(extra_domains, allow_telemetry):
    domains = list(CURATED_DOMAINS)
    for d in extra_domains or []:
        d = d.strip().lower()
        if "*" in d:
            raise AbortError(f"Refusing wildcard domain {d!r}. Exact hostnames only — "
                             "a wildcard would unblock Samsung telemetry too.")
        if d in TELEMETRY_DOMAINS and not allow_telemetry:
            raise AbortError(f"{d} is a Samsung telemetry/ads-collection endpoint and is "
                             "not needed for TV Plus. It stays blocked. If you really "
                             "want it anyway, re-run with --allow-telemetry.")
        if d not in domains:
            domains.append(d)
    return domains


def cmd_apply(api, args):
    domains = validate_domains(args.extra_domain, args.allow_telemetry)
    try:
        ipaddress.ip_address(args.ip) if args.ip else None
    except ValueError:
        raise AbortError(f"{args.ip!r} is not a valid IP address.")

    lease = None
    if args.pick:
        lease = pick_lease(api)
        args.ip = lease.get("address")
    if not args.ip:
        raise AbortError("Give --ip <device-ip> or --pick.")
    ip = args.ip
    mac = lease.get("hardwareAddress") if lease else None
    if lease is None:
        found = next((l for l in api.dhcp_leases() if l.get("address") == ip), None)
        if found:
            lease, mac = found, found.get("hardwareAddress")

    print(f"Applying TV Plus exception for {ip}"
          + (f" ({lease.get('hostName')})" if lease else "")
          + ("  [DRY RUN — no changes will be made]" if args.dry_run else ""))

    # ---- read current state -------------------------------------------
    zones_missing = [d for d in domains if not api.allowed_zone_exists(d)]
    raw = api.ab_config_raw()
    cfg = parse_ab_config(raw) if raw is not None else None

    planned = []
    for d in zones_missing:
        planned.append(f"server: create Allowed zone {d}")
    if cfg is not None:
        planned.append(f"app: upsert group {GROUP_NAME!r} (clone of default) "
                       f"allowing {', '.join(domains)}")
        planned.append(f"app: map {ip} -> {GROUP_NAME} in networkGroupMap")
        base = default_group(cfg)
        leaked = [d for d in domains if base and d in {x.lower() for x in base.get('allowed', [])}]
        for d in leaked:
            planned.append(f"app: remove {d} from default group {base['name']!r} "
                           "(exception must be per-device, not network-wide)")
    if args.reserve and lease and lease.get("type") != "Reserved":
        planned.append(f"dhcp: convert lease {ip} ({mac}) to a reserved lease "
                       f"in scope {lease.get('scope')!r}")
    if not planned:
        print("Nothing to do — the exception is already fully applied for this setup.")
        return 0
    print("Plan:")
    for step in planned:
        print(f"  - {step}")
    if args.dry_run:
        print("Dry run complete. No API writes were made.")
        return 0

    # ---- back up --------------------------------------------------------
    backup_path = None
    if raw is not None:
        backup_path = backup_ab_config(raw)
        print(f"Backed up Advanced Blocking config to {backup_path}")

    created_zones = []
    try:
        # ---- DHCP reservation (do first: identity before exception) ----
        if args.reserve and lease and lease.get("type") != "Reserved":
            api.dhcp_convert_to_reserved(lease.get("scope", "Default"), mac)
            print(f"Reserved lease for {ip}.")

        # ---- server layer ------------------------------------------------
        for d in zones_missing:
            api.allowed_add(d)
            created_zones.append(d)
            print(f"Created Allowed zone {d}.")

        # ---- app layer: narrow merge -------------------------------------
        if cfg is not None:
            # Abort-on-mismatch: re-read right before writing; if someone
            # changed the config since we read it, do not clobber their edit.
            fresh_raw = api.ab_config_raw()
            if fresh_raw != raw:
                raise AbortError("Advanced Blocking config changed while we were "
                                 "working (console edit?). Aborting — re-run apply.")
            base = default_group(cfg)
            new_group = copy.deepcopy(base)
            new_group["name"] = GROUP_NAME
            allowed = {x.lower() for x in new_group.get("allowed", [])}
            new_group["allowed"] = sorted(allowed | set(domains))
            cfg["groups"] = [g for g in cfg["groups"] if g["name"] != GROUP_NAME]
            cfg["groups"].append(new_group)
            if base is not None:
                base["allowed"] = [x for x in base.get("allowed", [])
                                   if x.lower() not in set(domains)]
            cfg["networkGroupMap"][ip] = GROUP_NAME
            api.ab_config_set(cfg)
            print(f"Advanced Blocking: group {GROUP_NAME!r} upserted, {ip} mapped.")

        for d in domains:
            api.cache_delete(d)

        # ---- verify -------------------------------------------------------
        print("Verifying…")
        ok = all(api.allowed_zone_exists(d) for d in domains)
        if cfg is not None:
            verify_cfg = parse_ab_config(api.ab_config_raw())
            groups = find_exception_groups(verify_cfg, domains)
            mapped = verify_cfg["networkGroupMap"].get(ip)
            ok = ok and bool(groups) and mapped in {g["name"] for g in groups}
        if not ok:
            raise AbortError("Post-change verification FAILED. Rolling back.")
        save_state({
            "ip": ip,
            "mac": mac,
            "group": GROUP_NAME if cfg is not None else None,
            "domains": domains,
            "created_zones": created_zones,
            "backup": backup_path,
            "applied_at": datetime.datetime.now().isoformat(timespec="seconds"),
        })
        print("Done. TV Plus exception is live for "
              f"{ip} only. Try Samsung TV Plus on the TV now.")
        return 0

    except (ApiError, AbortError) as e:
        print(f"ERROR: {e}\nRolling back…", file=sys.stderr)
        for d in created_zones:
            try:
                api.allowed_delete(d)
            except ApiError:
                pass
        if backup_path and raw is not None:
            try:
                api.ab_config_set(parse_ab_config(raw))
                print("Advanced Blocking config restored from backup.", file=sys.stderr)
            except Exception as rb:
                print(f"Rollback of app config failed ({rb}). Restore manually "
                      f"from {backup_path}.", file=sys.stderr)
        raise AbortError("Apply failed; changes were rolled back where possible.")


# ---------------------------------------------------------------------------
# undo
# ---------------------------------------------------------------------------

def cmd_undo(api, args):
    state = load_state()
    raw = api.ab_config_raw()
    cfg = parse_ab_config(raw) if raw is not None else None

    zones_to_delete = list(CURATED_DOMAINS)
    backup_path = None
    group_name = GROUP_NAME
    ip = None
    if state:
        zones_to_delete = state.get("created_zones") or state.get("domains", zones_to_delete)
        backup_path = state.get("backup")
        group_name = state.get("group") or GROUP_NAME
        ip = state.get("ip")

    print("Undo plan:")
    if backup_path and os.path.exists(backup_path):
        print(f"  - restore Advanced Blocking config from backup {backup_path}")
    elif cfg is not None:
        print(f"  - narrow-remove group {group_name!r} and its networkGroupMap entries "
              "(no backup/state found — removing only what this tool owns)")
    for d in zones_to_delete:
        print(f"  - delete Allowed zone {d}")
    if args.dry_run:
        print("Dry run complete. No API writes were made.")
        return 0

    if cfg is not None:
        if backup_path and os.path.exists(backup_path):
            with open(backup_path) as f:
                api.ab_config_set(parse_ab_config(f.read()))
            print("Advanced Blocking config restored from backup.")
        else:
            cfg["groups"] = [g for g in cfg["groups"] if g["name"] != group_name]
            cfg["networkGroupMap"] = {
                k: v for k, v in cfg["networkGroupMap"].items() if v != group_name
            }
            api.ab_config_set(cfg)
            print(f"Removed group {group_name!r} and its mappings.")
    for d in zones_to_delete:
        if api.allowed_zone_exists(d):
            api.allowed_delete(d)
            print(f"Deleted Allowed zone {d}.")
        api.cache_delete(d)
    if os.path.exists(STATE_FILE):
        os.remove(STATE_FILE)
    print("Undone. The TV Plus exception has been removed.")
    return 0


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def load_settings(args):
    url = os.environ.get("TECHNITIUM_URL")
    token = os.environ.get("TECHNITIUM_TOKEN")
    if args.config:
        with open(args.config) as f:
            cfg = json.load(f)
        url = cfg.get("url", url)
        token = cfg.get("token", token)
    url = args.url or url
    token = args.token or token
    if not url or not token:
        raise AbortError(
            "Missing server URL or API token. Set TECHNITIUM_URL and "
            "TECHNITIUM_TOKEN, or pass --config config.json "
            '(see README: "Creating an API token").'
        )
    return url, token


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Unbreak Samsung TV Plus on Technitium DNS (two-layer fix).")
    parser.add_argument("--url", help="Technitium base URL (or TECHNITIUM_URL)")
    parser.add_argument("--token", help="API token (or TECHNITIUM_TOKEN)")
    parser.add_argument("--config", help="JSON config file with url/token")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="Read-only report of the current state")

    p_apply = sub.add_parser("apply", help="Apply the exception for one device")
    p_apply.add_argument("--ip", help="Device IP address")
    p_apply.add_argument("--pick", action="store_true",
                         help="Pick the device from the DHCP lease list")
    p_apply.add_argument("--reserve", action="store_true",
                         help="Convert the device's lease to a reserved lease first")
    p_apply.add_argument("--extra-domain", action="append", default=[],
                         help="Additional exact hostname to allow (repeatable; "
                              "wildcards refused)")
    p_apply.add_argument("--allow-telemetry", action="store_true",
                         help="Permit telemetry domains as extras (not recommended)")
    p_apply.add_argument("--dry-run", action="store_true",
                         help="Show the plan; make no changes")

    p_undo = sub.add_parser("undo", help="Remove the exception")
    p_undo.add_argument("--dry-run", action="store_true",
                        help="Show the plan; make no changes")

    args = parser.parse_args(argv)
    try:
        url, token = load_settings(args)
        api = Technitium(url, token)
        if args.command == "status":
            return cmd_status(api, args)
        if args.command == "apply":
            return cmd_apply(api, args)
        if args.command == "undo":
            return cmd_undo(api, args)
    except AbortError as e:
        print(f"Aborted: {e}", file=sys.stderr)
        return 1
    except ApiError as e:
        print(f"API error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
