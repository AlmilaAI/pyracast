# Plant links

Collect inverter output and state without changing forecasts, settlement, incident records or customer mail.

## Where

- `src/pyracast/links/contract.py` defines the reader. Add a file in `src/pyracast/links/makers/` for a maker's hosts, calls, units, time labels, limits and refusals.
- `src/pyracast/links/runtime.py` leases one account to the single thread in the `links` container. The dispatcher sends account IDs. A null due time excludes push accounts.

## How it works

Confirm [account permissions](../PLANTS.md#maker-accounts). Keep plants owned by public bodies disconnected. Require security officer clearance for plants of 100 MWe or more, black-start sites and sites with IP telecontrol to TEİAŞ. Run
`uv run --locked pyracast link_source fusionsolar HOST USER --grant CODE PLANT_ID ADMIN_ID`
with one API code line on standard input. Repeat the grant option for each station, existing plant and workspace administrator's user ID. A replacement code must log in before taking over. Revoke by grant ID with `pyracast.links.accounts.revoke`. The last revocation clears credentials.

Collection defaults off. Enable with `PYRACAST_PLANT_LINKS=1` in the runtime environment. Inventory runs on connection and daily at 02:30 local time. Each endpoint spends its own allowance. Schedule today's hours from twelve minutes past, then daylight quarter-hour polls, seven-day repairs from 01:30 and one older batch per account per day. Divide scarce calls across the day and serve the oldest poll first. Each hourly response covers a local day. Work backwards through earlier days.

## Must hold

- Scope each send and commit to active grants on approved locations. Revocation fences pending writes. Split replies before storage. Keep encrypted compressed slices for 35 days outside dumps. Include them in application key rotation.
- Review rejected or uncertain logins. Temporary login failures back off from 30 minutes. Renew a lost session once. Check operator faults for blocked accounts, a day of silence or work waiting for quota. Provider errors say nothing about plant state.
- UTC arrays preserve nulls, state codes and poll time. Flag absent timestamps. Require connection and changed power or energy against a poll within 20 minutes.
- Require a meter for export. Leave ambiguous scale and direction undecided. Gross hours require every inverter present then throughout all five-minute slots. Read the latest revision including withdrawals.

## Check

Run `tests/test_plant_links.py` and `tests/test_fusionsolar.py` on PostgreSQL. Run `uv run --locked pyracast fusionsolar_simulator` locally. In debug mode use `127.0.0.1:8765`, any user and synthetic code `simulation`. Grant `NE=1` and `NE=2`, leaving `NE=3` out. Try `--legacy`, `--stuck`, `--late 90` or `--refuse getDevRealKpi 407`.
