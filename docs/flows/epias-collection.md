# EPİAŞ meter and plan data

Meter readings and first-version production plans (KGÜP) from EPİAŞ; `src/pyracast/metering/` owns them, and
[production-values.md](production-values.md) says which reading counts.

## Connecting a plant
- Workspace administrators confirm a named, unrestricted match with one real-time and at most one settlement
  result. Only local evidence affects confirmation and approval. PostgreSQL permits one enabled or held
  connection per code.
- An approved, confirmed match can connect in the next dispatcher cycle, which starts 30 s after the
  previous one ends. The card refreshes every 30 s. Held codes wait outside the batch. The original
  decision and current service survive the wait, even across administrator changes.
- Withdrawal or changed local evidence ends consent. A restored proposal carrying an earlier person's
  acceptance can connect once its region is approved again.
- A platform disconnect holds the code until platform resolution or replacement. Console rechecks of a
  live connection keep collecting and stay hidden from the workspace.

## The shared market account
- One account serializes requests across workspaces. Missing or invalid credentials pause it. A 429
  pauses it for Retry-After or one dispatcher cycle, whichever is longer.
- Work due that morning (plans, yesterday's readings) goes first (`src/pyracast/metering/market_priority.py`).

## Meter readings
- Market days and hour labels are Istanbul time ([IRRADIANCE.md](../IRRADIANCE.md)), while the nightly window
  is region-local. Settlement injection arrives the next month: an empty answer is unpublished, never zero.
- The nightly window ends at 09:00 region-local. Jobs retry half-hourly, and a lost claim is retaken 30 minutes
  later; any retry reaching 09:00 moves forward to 08:55, or to the end of a provider pause or lost lease if
  later, for one final attempt (none if the lease ends within a cycle of 09:00). Dispatch publishes one market
  job per cycle (about ten in the final five minutes, in due order). Open jobs fail at 09:00; in-flight
  requests still store.
- A job must still match its activation, configuration and provider identity at publication.
- A **meter period** governs provider history, repairs and outage detection. A revision gap, intervening
  holder, different EIC, changed real-time ID or changed established settlement ID starts another period.
  Recollect up to 90 real-time days and 12 settlement months, skipping complete periods under the same IDs.
  Superseded requests leave their slots open. The first dispatch can therefore revisit previously skipped slots.
- A **code run** changes only for gaps, intervening holders and EIC changes. First connection binds a
  compatible configuration in place. Later runs append configurations. Renumbering preserves eligible
  entered values and calibration.
- Immutable evidence records when each identity applied and became known. Migration dates current
  evidence only. Earlier identities remain unknown. A new real-time ID never inherits settlement.
- Missing or ambiguous settlement pauses new settlement reads, preserving history. Recheck daily.
  Learning or confirming the ID resumes collection. A different established ID in the scheduled directory
  requires [operator verification](platform-console.md) of both identities. Real-time collection continues.
- Unusable decoded answers (missing energy key, broken type/interval/page rule, or >10x power ceiling in
  `src/pyracast/metering/plausibility.py`) store nothing, fail the job and raise `market_response_changed` until
  the period succeeds or for a day after the last failure; refusals, empty and non-JSON answers keep their own
  outcomes.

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
