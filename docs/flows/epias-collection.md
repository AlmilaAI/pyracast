# EPİAŞ meter and plan data

Meter readings and first-version production plans (KGÜP) from EPİAŞ; `src/pyracast/metering/` owns them, and
[production-values.md](production-values.md) says which reading counts.

## Connecting a plant
- A code connects only after a person accepts the shown registered plant name with Connect or Switch; no lookup,
  approval, verification, restore or technical-details save connects on its own. One code belongs to at most one
  live or held plant in PostgreSQL.
- Only one real-time match, at most one settlement match, a non-empty registered name, no competing plant and no
  prior connection in another workspace let a workspace administrator connect directly; otherwise a platform
  administrator decides.
- A platform disconnect holds the code until platform resolution or another code connects. Console "Check again"
  verifies a held connection, or an enabled connection while no other code's proposal is open — without stopping
  collection and without appearing in the customer workspace panel.

## The shared market account
- One credential pair serves every workspace, and one account row admits every EPİAŞ request, one at a time. A
  429 pauses all of it for its Retry-After, never less than one dispatcher cycle; bad or missing credentials
  pause it too.
- Work due that morning (plans, yesterday's readings) goes first (`src/pyracast/metering/market_priority.py`).

## Meter readings
- Market days and hour labels are Istanbul time ([IRRADIANCE.md](../IRRADIANCE.md)), while the nightly window
  is region-local. Settlement injection arrives the next month: an empty answer is unpublished, never zero.
- The nightly window ends at 09:00 region-local. Its jobs retry every half hour, and a claim whose worker died
  is taken again half an hour later. A time that would reach 09:00 is brought forward to one lease before it
  (08:55), or to the end of a provider pause or of the lost claim's lease when later, so the job gets one more
  attempt; a lease that ends within a dispatcher cycle of 09:00 can leave none. The dispatcher publishes one
  market job per cycle, so about ten jobs can start in the last five minutes before 09:00, in the order they
  fall due. A job still open at 09:00 fails; an answer whose request started before then is still stored.
- A job pins connection revision, provider identity and configuration; any change supersedes it before it
  writes.
- A **meter period** (`src/pyracast/metering/meter_periods.py`) is an unbroken run of revisions measuring one
  meter identity: collection, repair, provider reading selection and outage scope follow it, while a revision
  gap, another EIC or realtime ID, a changed settlement ID or an intervening plant starts a new period whose
  initial batch re-collects up to 90 days realtime and 12 settlement months and hides earlier-period readings.
- A **code run** (`src/pyracast/metering/code_runs.py`) breaks only on a revision gap, another EIC or another
  plant holding the EIC in between: configurations, entered values and calibration evidence follow it. A new
  code run appends a configuration; a renumbered ID of the same code starts a new meter period while keeping the
  configuration, entered values and calibration.
- An initial batch skips days and months an earlier activation of the same meter period already collected whole
  under the current IDs and EIC.
- Unusable decoded answers (missing energy key, broken type/interval/page rule, or >10x power ceiling in
  `src/pyracast/metering/plausibility.py`) store nothing, fail the job and raise `market_response_changed` until
  the period succeeds or for a day after the last failure; refusals, empty and non-JSON answers keep their own
  outcomes. A resolved settlement ID is never cleared by a directory lookup.

## Production plans
- A plan link is the plant, its EIC and its units' EICs, without the market's own numbers, which it renumbers;
  a reconnect keeps the link only while that identity holds. A manual mapping wins on its dates.
- A saved hour sums the verified units' solar plan; a partial or non-solar reply is refused, an empty one
  ignored.
- A changed market response, judged as for meter readings on the plant's hourly total, stores nothing; the job
  records it, keeps its automatic returns and stays counted in `market_response_changed`, also while a retry,
  backfill or recheck is queued or running, until that day is stored, another link takes the day over, or a
  day has passed since its last changed answer.

## Checks
- `check_market_responses` and `check_settlement_corrections` are read-only host commands using the console
  permit (one call per permit, waiting while collection is due) and printing counts and fixed outcomes only.
  `check_market_responses` compares stored realtime, plan and settlement data (or `--stored-before DAY`) for the
  current meter period and plan link; `check_settlement_corrections` bounds settlement changes over the three
  months nightly collection no longer revisits.
