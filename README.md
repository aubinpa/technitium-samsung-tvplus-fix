# Unbreak Samsung TV Plus on Technitium DNS

Your Samsung TV shows **"no channels available"** in Samsung TV Plus, but Netflix and
everything else work fine. You run Technitium DNS Server with ad-blocking lists.
This tool fixes that — for the TV only, without unblocking Samsung ads or telemetry
for the rest of your network.

## Why it happens

Samsung TV Plus hard-depends on two hostnames that popular blocklists
(StevenBlack, HaGeZi Ultimate, and friends) classify as advertising:

- `ads.samsungads.com`
- `config.samsungads.com`

Despite the names, TV Plus will not load channels without them.

## Why every forum answer only half-works: the two layers

Technitium can block a name at **two independent layers**, and both must be fixed:

1. **The server's built-in blocking** (Settings → Blocking). Fixed by creating an
   **Allowed zone** for each hostname — one zone per exact hostname, no wildcards.
2. **The Advanced Blocking app**, which keeps its *own* groups and lists and does
   **not** share the server's blocking settings. Allowing the domains in the server
   settings alone still leaves Advanced Blocking returning NXDOMAIN. Fixed by
   creating a dedicated group — a clone of your default group with only the two
   TV Plus domains allowed — and mapping it to **the TV's IP address only**.

Doing just one layer is the reason most people conclude "allowing the domains
doesn't work." This tool does both, in one run, and verifies the result.

## What stays blocked

These Samsung endpoints are telemetry / ad collection. They are **not** needed for
TV Plus (verified), so the tool never unblocks them — for the TV or anyone else:

- `events.samsungads.com`
- `log-ingestion.samsungacr.com`
- `insights.samsung.com`

No wildcards are ever created. `*.samsungads.com` would let the telemetry back in;
this tool refuses wildcard domains outright.

## Requirements

- Technitium DNS Server (developed and verified against **15.6.2**)
- Advanced Blocking app (any recent 11.x) — if you don't run it, the tool detects
  that and applies just the server-layer fix
- Python 3.8+ (standard library only, nothing to pip install)
- An API token for your Technitium server (below)

## Creating an API token

In the Technitium web console: **Settings → API** (or your user menu →
**Create API Token**). Create a token and keep it somewhere safe — treat it like a
password. The tool needs permissions to manage zones, app config, and DHCP; if you
use a restricted user, test with `status` first (it's read-only).

## Setup

```bash
export TECHNITIUM_URL="http://dns.example.lan:5380"
export TECHNITIUM_TOKEN="<your API token>"
```

…or copy `config.example.json` to `config.json`, fill it in, and pass
`--config config.json`. Don't commit a real token to git — `config.json` is in
`.gitignore` for exactly that reason.

## Usage

### Check where you stand (read-only, changes nothing)

```bash
python3 samsung_tvplus_fix.py status
```

Reports the state of both layers, warns if the domains were allowed network-wide
in your default group (a common hand-fix mistake), and warns if the exception IP's
DHCP lease now belongs to a different MAC than when the exception was created
(DHCP drift).

### Apply the fix

```bash
# If you know the TV's IP:
python3 samsung_tvplus_fix.py apply --ip 192.0.2.50

# Or pick it from the DHCP lease list (likely TVs are sorted first):
python3 samsung_tvplus_fix.py apply --pick

# Recommended: pin the lease first so the per-IP exception can't drift
# to another device later:
python3 samsung_tvplus_fix.py apply --pick --reserve

# See exactly what would happen, changing nothing:
python3 samsung_tvplus_fix.py apply --ip 192.0.2.50 --dry-run
```

What `apply` does, in order:

1. Reads the current state of both layers.
2. **Backs up** the Advanced Blocking config to a timestamped file under
   `~/.local/share/samsungtvplus-fix/backups/` (override with `SAMSUNG_FIX_HOME`).
3. Optionally converts the TV's DHCP lease to a reserved lease.
4. Creates the two server Allowed zones (skipping any that already exist).
5. Merges into Advanced Blocking: clones your default group as `samsungtvplus`
   with only the curated domains allowed, maps your TV's IP to it, and removes the
   curated domains from the default group's allowed list if they were there
   (the exception belongs to the TV, not the whole network). It re-reads the config
   immediately before writing and **aborts if the config changed underneath it**,
   so a console edit you make mid-run is never clobbered.
6. Flushes the cached answers for the two domains.
7. Re-reads everything and verifies. If verification fails, it rolls back.

Extra domains: `--extra-domain some.host.name` (repeatable) adds an exact hostname
to the exception. Wildcards are refused, and the telemetry domains above are
refused unless you pass `--allow-telemetry` — you almost certainly don't want to.

### Undo

```bash
python3 samsung_tvplus_fix.py undo          # or add --dry-run to preview
```

Restores the Advanced Blocking config from the pre-apply backup and deletes the
Allowed zones the tool created. If no backup/state exists, it falls back to
narrowly removing only its own group and mappings.

## Troubleshooting

- **TV Plus still shows no channels after apply.** Power-cycle the TV (it caches
  DNS aggressively), then check `status`. Also confirm the TV is actually using
  your Technitium server for DNS and that the IP you applied for is the TV's
  *current* IP — if it changed, re-run `apply` with the new IP (and use
  `--reserve` this time).
- **It worked, then broke weeks later.** Two usual suspects: the TV's IP drifted
  (`status` warns about MAC drift), or Samsung changed something — check your
  Technitium query log for newly blocked `*.samsung*.com` names from the TV's IP.
- **`apply` aborts with "config changed while we were working".** Someone (you?)
  saved the Advanced Blocking config in the console during the run. Just re-run.
- **"Unrecognized schema — refusing to write."** Your Advanced Blocking version's
  config format differs from what this tool was verified against. It refuses
  rather than guess. Open an issue with your app version.
- **Token errors.** `status` is the safe way to test a token/user: it only reads.

## How the domain list is maintained

The curated set is a versioned constant in the script — it is **never fetched
remotely** (a downloaded allowlist would be a supply-chain hole in a security
tool). A domain only joins the set with evidence: a TV model, the broken feature,
and a Technitium query-log excerpt showing that domain being blocked from the TV.
Open an issue with those three things if Samsung moves the goalposts again.

## Notes

- The exception is **per-IP**, because Advanced Blocking groups map by client IP —
  DNS carries no MAC or vendor identity. The reservation step exists because a
  per-IP exception is only as durable as the lease behind it.
- Developed against Technitium DNS Server 15.6.2 / Advanced Blocking 11.x, where
  the full sequence (and the failure of the server layer alone) was verified live.
- License: MIT (see `LICENSE`). This is an unofficial community tool, not
  affiliated with Technitium or Samsung.
