# Plant links

Readings bypass forecasting and settlement.

## Where

Under `src/pyracast/links/`, see `connections.py` (grants), `installers.py` (delegation), `runtime.py` (leases), `makers/` (adapters), `inverters.py` (member readings) and `site_readings.py` (portfolio counts).

## How it works

Default 404. Enable `PYRACAST_PLANT_LINKS=1` in runtime and web Compose interpolation.

[Eligibility](../PLANTS.md#maker-accounts) excludes public bodies. Black-start, TEİAŞ IP telecontrol or ≥100 MWe require clearance. Self-service blocks that capacity using inverter or export power, otherwise DC.

Only collectors log in. Preserve matches and quotas. Collection needs administrator confirmation after approval.

`uv run --locked pyracast link_source fusionsolar HOST USER --grant CODE PLANT_ID ADMIN_ID`, one code via stdin. Repeat `--grant` per station. Revoke via `pyracast.links.accounts.revoke`.

Inventory on connection and daily at 02:30 local. Budget endpoints separately, oldest poll first. Schedule hours from minute twelve, daylight quarter-hours, seven-day repairs from 01:30 and one older batch daily per account. Read local days backwards.

## Must hold

- `/installer/` retains fragment tokens across reloads. Cookie-free, uncached previews cannot submit. Lock submissions by account and revision. Recheck issuing administrator, ownership, withdrawal and 14-day expiry. Inspection acknowledges one silence without resolving it.
- Store only digest and issuance metadata. Revalidate before reconstructing installer links. Share invitation budgets. Email requesting administrators once at selection. Keep `/fusionsolar/` closed until every Turkish label in `web/src/features/workspace/connections/fusionsolar.ts` is verified.
- `notices.py` groups [mail](email-transport.md) by workspace, account and cause. Any plant reporting for 24 hours rearms login warnings. Group withdrawals for 30 minutes. After 24 hours new withdrawals warn again. Send 08:00–18:00 Istanbul, otherwise 08:30. Recheck access and administrator. Recovery cancels unsent warnings.
- Restrict setup credentials and login retries to owners. Rotate pending codes on withdrawal, replacement or expiry. Hide accepted credentials. Encrypt all listed stations’ names, codes, capacities and coordinates until selection or 24 hours, even when disabled.
- Fence sends and writes by approved active grants. Split before storage. Retain consent and revocation user IDs. Revocation preserves history, clearing credentials on last grant. Purging it deletes login. Rotate discovery and compressed slices with application keys. Keep slices outside dumps 35 days.
- Preserve collection through selection, cancellation and listing failure. Show retry times. Keep missing stations until removed or relisted.
- Limit logins to four per 10 minutes. Retry interruptions once after 30 minutes, then resume from Settings or `pyracast link_source --retry ACCOUNT_ID`. Alert operators on blocks, day-long silence or quota delays.
- Preserve double-precision UTC arrays, nulls and units. Undated positive readings require per-inverter movement. Count only previous reporters. Two daylight hours of misses ≤60 minutes apart establish silence until data returns.
- Confirm connected zeros against producing peers twice. Bridge ≤45 minutes. Whole-field zero resets evidence. Discount earliest exceptions by rounded unit count. On ties show candidates, count excess, leave drafts blank.
- Show latest-quarter totals with participation. Date old readings. Show daily kWh overnight. Draft with rated AC, never inferred DC or stations. Isolate portfolio link timeouts.
- Require metered export, known scale and direction. Gross hours require every inverter throughout five-minute slots. Honor revisions including withdrawals.

## Check

Run `tests/test_{link_setup,plant_links,fusionsolar}.py` on PostgreSQL and `web/tests/{connections,inverters}.spec.ts`. Simulate with `uv run --locked pyracast fusionsolar_simulator --setup --sites 50` at `127.0.0.1:8765`. Without setup use code `simulation`.
