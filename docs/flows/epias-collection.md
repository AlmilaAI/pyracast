# EPİAŞ meter and plan data

`src/pyracast/metering/` owns readings and first-version production plans (KGÜP).
[production-values.md](production-values.md) says which reading counts.

## Connecting a plant
- Workspace administrators confirm the registered name of one unrestricted real-time match with at most
  one settlement result. The customer version covers visible state only. A receipt identifies the submission.
  Separate private evidence pins the code, name and meter IDs.
- Withdrawal ends consent. A different or lost match replaces the offer. Learning a missing settlement ID
  once preserves consent, as do equivalent checks. Pending and failed retries pause activation.
  A refused manual choice alone leaves a matching offer intact.
- PostgreSQL allows one enabled or held connection per code. Approved confirmations wait outside the batch
  while blocked, retaining service and consent across administrator changes. Dispatch restarts 30 s after
  each cycle. Settings refreshes every 30 s.
- Platform disconnects hold codes until resolution or replacement. Live rechecks stay private and collection
  continues. An omitted settlement ID carries only for the same meter or explicit console review of a live
  or operator-held code.

## The shared market account
- One account serializes requests across workspaces. Missing or invalid credentials pause it. A 429
  pauses it for Retry-After or one dispatcher cycle, whichever is longer.
- Work due that morning (plans, yesterday's readings) goes first (`src/pyracast/metering/market_priority.py`).

## Meter readings
- Market days and hour labels are Istanbul time ([IRRADIANCE.md](../IRRADIANCE.md)), while the nightly window
  is region-local. Settlement injection arrives the next month: an empty answer is unpublished, never zero.
- Jobs retry after 30 minutes, including lost claims. Retries reaching the 09:00 local cutoff move to
  08:55 or the later pause or lease expiry. There is no final attempt if the lease ends within one cycle of
  cutoff. Dispatch publishes one job per cycle in due order (about ten in the final five minutes).
  Open jobs fail at cutoff. In-flight requests still store.
- A job pins connection revision, provider identity and configuration; any change supersedes it before it
  writes.
- A **meter period** (`src/pyracast/metering/meter_periods.py`) is an unbroken run of revisions measuring one
  meter identity: collection, repair, provider reading selection and outage scope follow it, while a revision
  gap, another EIC or realtime ID, a changed settlement ID or another plant holding that EIC starts a new period
  which hides older readings and collects up to 90 realtime days and 12 settlement months.
- A **code run** (`src/pyracast/metering/code_runs.py`) breaks only on a revision gap, another EIC or another
  plant holding that EIC: configurations, entered values and calibration follow it. First connection updates the
  run-zero configuration in place when its EIC is blank or matches (`src/pyracast/metering/plant_codes.py`);
  subsequent new code runs append a configuration, while a renumbered ID starts a new meter period and keeps
  the configuration, entered values and calibration.
- Initial batches skip complete days and months for this period, IDs and EIC.
- Unusable decoded answers (missing energy key, broken type/interval/page rule, or >10x power ceiling in
  `src/pyracast/metering/plausibility.py`) store nothing, fail the job and raise `market_response_changed` until
  the period succeeds or for a day after the last failure; refusals, empty and non-JSON answers keep their own
  outcomes. A resolved settlement ID is never cleared by a directory lookup.

## Production plans
- A plan link is the plant, its EIC and its units' EICs, without the market's own numbers, which it renumbers;
  a reconnect keeps the link only while that identity holds. A manual mapping wins on its dates.
- A manual link is checked against the dated plant catalogue at save and on each read: missing evidence
  allows it, an ambiguous or failed check refuses it, and a contradiction refuses the save or marks the
  link contradicted so covered days keep failing, supply no official plan hours, and keep masking
  shadowed automatic links until revoked.
- A saved hour sums the verified units' solar plan; a partial or non-solar reply is refused, an empty one
  ignored.
- A changed market response (including a wrong-typed plant-list EIC) stores nothing; the job records it,
  keeps its automatic returns and stays counted in `market_response_changed` — even while a retry, backfill
  or recheck runs — until that day stores, another link takes over, or a day passes.

## Checks
- Platform administrators run read-only checks through collection, one logical call per console permit.
  Checks yield to due work and print only counts and fixed outcomes.
- `check_market_responses` compares the given realtime day, plan day and settlement month against what
  the current meter period and plan link stored (newest copy, or newest before `--stored-before DAY`, so
  a change the nightly re-read already stored is still seen). `check_settlement_corrections` bounds
  changes in stored settlement hours between reads and re-reads the three months nightly collection no
  longer revisits; a month without stored hours is not re-read and leaves the run incomplete.
