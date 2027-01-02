# Plant links

Collect inverter output and state independently of forecasts, settlement, incidents and mail.

## Where

Under `src/pyracast/`, `api/links.py` serves administrators and installers. In `links/`, `connections.py` owns grants, `installers.py` handles delegation and `runtime.py` leases account IDs to the single-threaded collector. Implement `contract.py` under `makers/`.

## How it works

Default off (404). Set `PYRACAST_PLANT_LINKS=1` in runtime and web Compose interpolation. Existing member URLs remain available.

Check [eligibility](../PLANTS.md#maker-accounts). Exclude public bodies. Require security clearance for black-start, TEİAŞ IP telecontrol or ≥100 MWe. Self-service blocks that capacity using inverter or export power, otherwise DC.

Settings offers guided FusionSolar setup or a private installer link. Only the collector logs in. Settings polls for results. Only administrator confirmation grants collection. Add plant re-lists stations for the selected location, prefills standard registration and preserves quota checks. Match after approval.

Operators run `uv run --locked pyracast link_source fusionsolar HOST USER --grant CODE PLANT_ID ADMIN_ID`, supplying one code on stdin. Repeat `--grant` per station. Revoke by ID with `pyracast.links.accounts.revoke`.

Inventory on connection and daily at 02:30 local. Budget endpoints separately, oldest poll first. Schedule hours from minute twelve, daylight quarter-hours, seven-day repairs from 01:30 and one older batch daily per account. Hourly responses cover local days. Work backwards.

## Must hold

- `/installer/` clears the fragment. Cookie-free, uncached previews cannot submit. Lock submissions by account and revision. Recheck issuing administrator, ownership, withdrawal and 14-day expiry. Inspection acknowledgment never resolves silence.
- Store only the link digest and issuance metadata. The [mailer](email-transport.md) reconstructs the same link after revalidation. Account connection intents with a subject identify installer links by subject and workspaces by provider. Keep `/fusionsolar/` closed until every Turkish label in `web/src/features/workspace/connections/fusionsolar.ts` is verified.
- Only owners see setup credentials or retry login. Hide accepted codes. Replace on success. Encrypt station names, codes, capacities and selected coordinates until selection or 24 hours. Enforce expiry even disabled.
- Fence sends and writes by approved active grants. Split before storage. Retain consent and revocation user IDs. Revocation preserves history, clearing credentials on last grant. Purging it deletes login. Rotate discovery and compressed slices with application keys. Keep slices outside dumps 35 days.
- Preserve collection through selection, cancellation and listing failure. Show retry times. Keep missing stations until removed or relisted.
- Limit logins to four per ten minutes. Retry interruptions once after 30 minutes, then resume from Settings or `pyracast link_source --retry ACCOUNT_ID`. Alert operators on blocks, day-long silence or quota delays.
- Keep double-precision UTC arrays, nulls and consistent units. Only repeated daylight observations ≤60 minutes apart establish silence. Changed power or energy counts across gaps.
- Require metered export. Leave ambiguous scale and direction undecided. Gross hours require every inverter throughout five-minute slots. Honor latest revisions including withdrawals.

## Check

Run `tests/test_{link_setup,plant_links,fusionsolar}.py` on PostgreSQL and `web/tests/connections.spec.ts`. Debug locally with `uv run --locked pyracast fusionsolar_simulator --setup --sites 50` at `127.0.0.1:8765`. Try `--legacy`, `--stuck`, `--late 90` or `--refuse getDevRealKpi 407`. Without setup use synthetic code `simulation`.
