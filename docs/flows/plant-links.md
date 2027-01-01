# Plant links

Collect output and device state silently. These records have no effect on forecasts, settlement, incidents, screens or mail.

## Where

- `src/pyracast/links/contract.py` defines the reader. Add an adapter in `src/pyracast/links/makers/` named after its maker key. It owns allowed hosts, read paths, units, time labels, batching and refusal translation.
- `src/pyracast/links/runtime.py` owns the account lease and session. The background process runs a separate worker for the links queue.

## How it works

Confirm [account permissions](../PLANTS.md#maker-accounts) first. Keep public sites disconnected. Require security officer clearance for plants of 100 MWe or more, black-start sites and sites with IP telecontrol to TEİAŞ. Run
`uv run --locked pyracast link_source fusionsolar HOST USER --grant CODE PLANT_ID ADMIN_ID`
with one API secret line on standard input. Repeat the grant option for each external code, existing plant and workspace administrator's user ID. The command prints only the account ID. Repeating it replaces the credentials and resumes a blocked account. Omitted grants remain active. Revoke by grant ID with `pyracast.links.accounts.revoke`.

Collection is off by default. Set `PYRACAST_PLANT_LINKS=1` for the dispatcher and worker to enable it. The dispatcher sends account IDs. Each lease checks inventory on connection and at 02:30 local time, requests live readings every daylight quarter and checks completed hours at twelve minutes past. With a 25-call daily allowance, reserve 05:12 through 21:12 for the current day in Türkiye. Each read covers the day so far. The seven-day repair starts at 01:30. Older hours and monthly sets of daily totals run newest first, subject to endpoint limits.

## Must hold

- Scope every send and commit to active grants on approved locations. Each grant inherits its workspace through its plant. A revoked grant invalidates a pending batch. Never retain a response envelope covering multiple sites.
- A refused or uncertain login needs operator review. Renew a lost session once. Throttling delays that endpoint on that account. Provider errors say nothing about plant state.
- Device days use UTC slots. Preserve nulls and original state codes. Untimed snapshots record poll time and a missing time flag. Only changed power or energy establishes movement.
- Keep grid export separate from gross AC. Leave meter scale and direction undecided. Count the maker's gross energy only with every expected inverter reporting throughout the hour. Append late values, corrections and withdrawals. Keep encrypted compressed reply slices for 35 days outside dumps.

## Check

Run `tests/test_plant_links.py` and `tests/test_fusionsolar.py` on PostgreSQL. For local development run `uv run --locked pyracast fusionsolar_simulator`. With debug enabled use host `127.0.0.1:8765`, any user and the synthetic code `simulation`. Grant `NE=1` and `NE=2`, leaving `NE=3` out. Try `--legacy`, `--stuck`, `--late 90` or `--refuse getDevRealKpi 407`.
