# EPİAŞ meter and plan data

`src/pyracast/metering/` owns market collection ([production-values.md](production-values.md)).

## Connecting a plant
- Plants sharing codes retain separate connections, approval, consent, restrictions and history.
  Workspace administrators confirm one unrestricted realtime name (at most one settlement match).
  Versions hash visible state. Receipts bind submissions to displayed proposals through live
  connection changes. Private evidence pins code, name and IDs.
- Workspaces share one complete directory per source. Matches last six hours from retrieval.
  Absence requires retrieval since request; earlier misses share a five-minute recheck; new
  listings check settlement. Incomplete answers decide nothing.
- Withdrawal ends consent. Changed or lost matches replace offers. Equivalent checks, delayed
  refreshes, administrator changes and learned settlement IDs preserve consent. Pending retries
  pause activation. Manual refusal alone keeps matching offers.
- Activation requires approval and fresh matches. Each cycle (30s) rechecks identity and consent
  under both edition locks. Unverifiable receipts require fresh confirmation.
- Restore rechecks the interrupted code. Only an equivalent first match carries consent.
  Changed evidence, absence or ambiguity ends it across retries and restorations.
- Platform disconnects hold codes until resolution or replacement. Private live rechecks preserve
  collection. Only the same meter retains omitted settlement IDs. Manual reviews check both
  directories. Ambiguous reconnects need operator choice and confirmation, including held codes.
- PostgreSQL locks connections at read committed. Knowledge advances per connection.
  Openings check the preceding revision's evidence. Absent settlement switches require activation
  with a recorded actor. Updates need matching current revision evidence; incomplete histories need
  authorized reconnection. Repair independent connections forward.

## The shared market account
- One account serializes workspace requests. Missing or invalid credentials, 429 (Retry-After or
  default, minimum one cycle) and 503 with Retry-After pause it. Revocation preserves pauses.
- Morning-due work (plans, yesterday's readings) goes first (`src/pyracast/metering/market_priority.py`).

## Meter readings
- Market days and hours use Istanbul time ([IRRADIANCE.md](../IRRADIANCE.md)). Nightly windows
  are region-local. Settlement arrives next month. Empty means unpublished, never zero.
  Incomplete rereads preserve complete days.
- Nightly jobs retry half-hourly until 09:00 locally, including lost claims; later retries move to
  08:55, pause or lease expiry unless a lease ends within a cycle. Dispatch sends one due job per
  cycle. Pre-send lease loss keeps retries. At 09:00 open jobs fail; in-flight replies store.
- Collection logs sends before transmission and commits whole days and months with permit
  settlement; availability commits separately. Reconciliation recovers missing stamps and
  unfinished updates without another call. Binning, erasure and authority changes keep answers;
  configuration, revision or identity changes supersede updates.
- Identical answers share an edition; conflicting revisions and lost hours stay quarantined. Only
  confirmed `withdraw_meter_edition` notices withdraw hours.
- Collection, repair, selection and outages follow the **meter period**
  (`src/pyracast/metering/meter_periods.py`). Local gaps or changed EIC, realtime or settlement ID
  (established, or a confirmed retry's retained absent ID) start a period, hiding older readings
  and backfilling up to 90 realtime days and 12 settlement months (skipping complete matching
  periods). Superseded jobs leave slots open.
- Configurations, entries and calibration follow the **code run** (`src/pyracast/metering/code_runs.py`):
  only local gaps or EIC changes break it. First connection updates a compatible run-zero
  configuration in place (`src/pyracast/metering/plant_codes.py`); later runs append. Renumbering
  keeps configuration, entries and calibration.
- Immutable evidence records effective and knowledge times. Migration dates current heads only. New
  realtime IDs never inherit settlement. Absent or ambiguous settlement pauses reads, keeps history
  and rechecks daily until confirmed, resuming the period. Changed established settlement IDs hold
  settlement until [operator verification](platform-console.md) of both IDs; realtime changes need
  private review while live.
- Schema failures create no edition; values over 10x ceiling
  (`src/pyracast/metering/plausibility.py`) block plant updates. Both raise `market_response_changed`
  until success or a day later; transport, JSON and unpublished errors keep retry rules.
  Only a verified proposal matching the product attests a request's code. Directory lookups never
  clear resolved settlement IDs; omitted IDs leave settlement request EIC and match date empty,
  even after reconfirmation.

## Production plans
- Plant and unit EICs identify links across renumbering and reconnection when every intervening
  local revision holds it, regardless of timestamps. Dated manual links win and check the
  dated catalogue on save or read: missing passes, ambiguity or failure blocks, contradictions
  block saving or mask covered days and shadowed automatic links until revoked.
- First-version plan (KGÜP) totals need one response or proven edition across units and pages.
  Unproven complete days count as received for rechecks without totals; empty replies stay
  unpublished. Partial failure keeps validated siblings eligible. Older pages never replace the last
  complete receipt.
- Invalid replies raise `market_response_changed` across retries and rechecks until a complete day
  arrives, the link changes or a day passes.
- `src/pyracast/metering/official_schedule_knowledge.py` orders per-plant decisions; dispatch
  publishes missed post-commit availability stamps.

## Checks
- Platform admins run read-only checks (one logical call per permit, yielding to due work) with
  counts and fixed outcomes.
- `check_market_responses` compares daily realtime, plan and monthly settlement data with current
  period and link records (latest eligible before `--stored-before DAY`). Withheld receipts block
  older totals. `check_settlement_corrections` bounds changes across reads, rereads three months
  beyond nightly runs and skips incomplete months.
