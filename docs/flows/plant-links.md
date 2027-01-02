# Plant links

Collect inverter readings independently of forecasts and settlement.

## Where

Under `src/pyracast/links/`, see `connections.py`, `installers.py`, `runtime.py` and `inverters.py`. Implement `contract.py` under `makers/`.

## How it works

Off by default (404). Set `PYRACAST_PLANT_LINKS=1` in runtime and web Compose interpolation.

Check [eligibility](../PLANTS.md#maker-accounts). Exclude public bodies. Require security clearance for black-start, TEİAŞ IP telecontrol or ≥100 MWe. Self-service blocks that capacity using inverter or export power, otherwise DC.

Only the collector logs in. Registration prefills from the encrypted list, preserving matches and quotas. Collection requires administrator confirmation after approval.

Operators run `uv run --locked pyracast link_source fusionsolar HOST USER --grant CODE PLANT_ID ADMIN_ID`, supplying one code on stdin. Repeat `--grant` per station. Revoke by ID with `pyracast.links.accounts.revoke`.

Inventory on connection and daily at 02:30 local. Budget endpoints separately, oldest poll first. Schedule hours from minute twelve, daylight quarter-hours, seven-day repairs from 01:30 and one older batch daily per account. Read local days backwards.

## Must hold

- `/installer/` keeps the token in the fragment for reloads. Cookie-free, uncached previews cannot submit. Lock submissions by account and revision. Recheck issuing administrator, ownership, withdrawal and 14-day expiry. Inspection acknowledges one silence without resolving it.
- Store only digest and issuance metadata. Revalidate before reconstructing installer links. Share invitation budgets. Email the requesting administrator once when plants await selection. Keep `/fusionsolar/` closed until every Turkish label in `web/src/features/workspace/connections/fusionsolar.ts` is verified.
- `notices.py` groups [mail](email-transport.md) by workspace, account and cause. Any plant reporting for 24 hours rearms login warnings. Group withdrawals for 30 minutes. After 24 hours new withdrawals warn again. Send 08:00–18:00 Istanbul, otherwise 08:30. Recheck access and administrator. Recovery cancels unsent warnings.
- Only owners see setup credentials or retry login. Rotate pending codes on withdrawal, replacement or expiry. Keep accepted credentials hidden until disconnection. Encrypt all listed stations’ names, codes, capacities and coordinates until selection or 24 hours, even when disabled.
- Fence sends and writes by approved active grants. Split before storage. Retain consent and revocation user IDs. Revocation preserves history, clearing credentials on last grant. Purging it deletes login. Rotate discovery and compressed slices with application keys. Keep slices outside dumps 35 days.
- Preserve collection through selection, cancellation and listing failure. Show retry times. Keep missing stations until removed or relisted.
- Limit logins to four per ten minutes. Retry interruptions once after 30 minutes, then resume from Settings or `pyracast link_source --retry ACCOUNT_ID`. Alert operators on blocks, day-long silence or quota delays.
- Keep double-precision UTC arrays, nulls and units. Connected zero counts. Undated positive readings need movement per inverter. Daylight misses ≤60 minutes apart for two hours establish silence until data returns. Account for recorded outages.
- Require metered export. Leave ambiguous scale and direction undecided. Gross hours require every inverter throughout five-minute slots. Honor latest revisions including withdrawals.

## Check

Run `tests/test_{link_setup,plant_links,fusionsolar}.py` on PostgreSQL and `web/tests/connections.spec.ts`. Debug locally with `uv run --locked pyracast fusionsolar_simulator --setup --sites 50` at `127.0.0.1:8765`. Try `--legacy`, `--stuck`, `--late 90` or `--refuse getDevRealKpi 407`. Without setup use synthetic code `simulation`.
