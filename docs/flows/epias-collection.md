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
- Meter requests compete only with a bound period store. In-memory storage is test-only.
- Each provider, EIC, product, numeric ID, public scope, zone and hour contract shares one feed.
  Its first subscription opens 90 completed real-time days or 12 full settlement months.
  Collection outlives the last plant. Reconnecting or editing on active feeds only projects held answers.
- Istanbul time governs market labels and midnight to 09:00 collection ([IRRADIANCE.md](../IRRADIANCE.md)).
  Refresh seven days and two completed months (three on Mondays). Reopening restores unfinished checks.
  Repair up to 31 older gaps per feed nightly, newest first. A sent page counts unless refused for
  credentials or rate limits. Three charged nights without a valid answer open an incident.
  Valid incomplete answers leave visible gaps.
- Ordinary checks allow three transport attempts. Yesterday retries half-hourly through 08:55,
  respecting provider pauses. In-flight calls can finish after nine. Partial or empty answers
  end a check. Older rolling days allow three publication checks nightly. Settlement waits
  for scheduled collection.
- **Meter periods** follow consecutive revisions until a gap, changed EIC or ID, or intervening holder.
  Freeze entry floors per product. Real-time starts 90 days before entry. Settlement starts at the
  later of the oldest of 12 completed months and 366 days before entry. Project only eligible hours
  starting on or after production begins under the current configuration. Implausible power affects
  only that plant. Reconcile incomplete rereads before replacing complete evidence.
- A **code run** (`src/pyracast/metering/code_runs.py`) breaks only on a revision gap, another EIC or another
  plant holding that EIC: configurations, entered values and calibration follow it. First connection updates the
  run-zero configuration in place when its EIC is blank or matches (`src/pyracast/metering/plant_codes.py`);
  subsequent new code runs append a configuration, while a renumbered ID starts a new meter period and keeps
  the configuration, entered values and calibration.

## Production plans
- A plan link is the plant, its EIC and its units' EICs, without the market's own numbers, which it renumbers;
  a reconnect keeps the link only while that identity holds. A manual mapping wins on its dates.
- A manual link is checked against the dated plant catalogue at save and on each read: missing evidence
  allows it, an ambiguous or failed check refuses it, and a contradiction refuses the save or marks the
  link contradicted so covered days keep failing, supply no official plan hours, and keep masking
  shadowed automatic links until revoked.
- A saved hour sums the verified units' solar plan; a partial or non-solar reply is refused, an empty one
  ignored.
- A changed plan response (including a wrong-typed plant-list EIC) stores nothing. The job records it,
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
