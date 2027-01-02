# Plant links

Collect inverter output and state independently of forecasts, settlement, incident records and mail.

## Where

- `src/pyracast/api/links.py` serves direct workspace administrators. `src/pyracast/links/connections.py` owns setup and grants.
- `src/pyracast/links/contract.py` defines the reader. Add maker hosts, calls, units, time labels, limits and refusals under `src/pyracast/links/makers/`.
- `src/pyracast/links/runtime.py` leases accounts to the single-threaded `links` collector. Dispatch account IDs only when enabled. Null due times exclude push accounts and paused drafts.

## How it works

Default off. Set `PYRACAST_PLANT_LINKS=1` in both the runtime environment and Compose interpolation for web. Settings groups data connections and members. Existing member URLs work either way.

Confirm [account permissions](../PLANTS.md#maker-accounts). Keep public bodies disconnected. Require security officer clearance for plants of 100 MWe or more, black-start sites and sites with IP telecontrol to TEİAŞ. Self-service blocks the capacity threshold using inverter or export power, falling back to DC when both are missing.

Create the user in FusionSolar. Only the collector signs in and lists stations. Confirm matches against existing plants. Only the owning workspace sees login details or retries a refused login. For operator provisioning use
`uv run --locked pyracast link_source fusionsolar HOST USER --grant CODE PLANT_ID ADMIN_ID`
with one API code on stdin. Repeat `--grant` per station. Revoke by grant ID with `pyracast.links.accounts.revoke`.

Inventory runs on connection and daily at 02:30 local. Budget each endpoint separately. Schedule today's hours from twelve minutes past, daylight quarter-hour polls, seven-day repairs from 01:30 and one older batch per account daily. Spread scarce calls, oldest poll first. Each hourly response covers a local day. Work backwards.

## Must hold

- Hide each code after acceptance. Replace only after successful login. Encrypt station names, codes and capacities until selection or 24 hours. Retention enforces expiry even when disabled.
- Fence sends and writes by active grants on approved locations. Split replies before storage. Revocation preserves history and clears credentials on the last grant. Purging the last grant deletes its login. Rotate encrypted compressed slices and discovery with application keys. Keep slices outside dumps for 35 days.
- Selection, failure and cancellation preserve collection. Show retry times for refused lists. Mark missing stations until explicitly removed or listed again. Retain numeric user IDs for consent and removal.
- After an interrupted login wait 30 minutes and retry once. After two interruptions resume from Settings or `pyracast link_source --retry ACCOUNT_ID` with the stored code. Allow at most four logins per ten minutes.
- Alert operators on blocked accounts including setup, day-long silence or quota delays.
- Store UTC arrays in double precision. Preserve nulls and reject unit changes within a slice. Changed power or energy counts across any gap. Only repeated daylight observations at most 60 minutes apart establish silence.
- Require metered export. Leave ambiguous scale and direction undecided. Gross hours require every inverter throughout all five-minute slots. Read latest revisions including withdrawals.

## Check

Run `tests/test_link_setup.py`, `tests/test_plant_links.py` and `tests/test_fusionsolar.py` on PostgreSQL. In debug mode try `uv run --locked pyracast fusionsolar_simulator --setup --sites 50` at `127.0.0.1:8765`, optionally with `--legacy`, `--stuck`, `--late 90` or `--refuse getDevRealKpi 407`. Without setup use synthetic code `simulation`.
