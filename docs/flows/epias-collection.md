# EPİAŞ meter and plan data

`src/pyracast/metering/` owns market collection.
[production-values.md](production-values.md) says which reading counts.

## Connecting a plant
- Plants may share codes. Each has one connection, local approval, consent, restrictions and history.
  Workspace administrators confirm one unrestricted realtime name (at most one settlement match).
  Versions hash visible state. Receipts identify submissions. Private evidence pins code, name and IDs.
- One complete platform directory per source serves all workspaces: positives last six hours from
  acquisition, absence needs acquisition since the request, earlier misses share a five-minute
  recheck, newly listed codes check settlement and incomplete answers decide nothing.
- Withdrawal ends consent; changed/lost matches replace offers; equivalent checks, delayed
  refreshes and learned settlement IDs keep consent. Pending retries pause activation; manual
  refusal alone keeps matching offers.
- Only fresh matches qualify for activation each cycle (30s). Activation locks both editions,
  rechecking identity and consent. Administrator changes preserve consent. Invalid proof needs
  fresh confirmation.
- Restore rechecks the interrupted code; only an equivalent first match carries consent. Changed
  evidence, absence or ambiguity ends it across retries and restorations; activation needs approval.
- Platform disconnects hold codes until resolution or replacement; live rechecks stay private while
  collecting. Omitted settlement IDs carry only for the same meter. Manual reviews check both
  directories. Ambiguous reconnects need operator choice and confirmation, including held codes.
- PostgreSQL locks connections at read committed. Revisions require opening evidence matching
  prior settlement updates (absent switches on activation only). Only current revisions enrich;
  missing ones await activation. Independent connections repair forward.

## The shared market account
- One account serializes requests across workspaces. Missing/invalid credentials, 429 (at least one
  cycle; Retry-After or default) and 503 with Retry-After pause it; mid-request revocation preserves
  pauses.
- Morning-due work (plans, yesterday's readings) goes first (`src/pyracast/metering/market_priority.py`).

## Meter readings
- Market days/hours use Istanbul time ([IRRADIANCE.md](../IRRADIANCE.md)); nightly windows are
  region-local. Settlement arrives next month; empty means unpublished, never zero. Partial/empty
  rereads keep complete days.
- Nightly jobs retry half-hourly until 09:00 region-local (including lost claims); retries past
  cutoff move to 08:55 or later pause/lease expiry unless a lease ends within a cycle. Dispatch
  sends one due job per cycle (~10 in the last five minutes). Pre-send lease loss keeps retries. At
  09:00 open jobs fail; in-flight answers store.
- Collection logs sends before transmission and commits whole days/months with permit settlement;
  availability commits separately. Reconciliation recovers missing stamps and unfinished updates
  without another call. Binning, erasure and authority changes keep answers; configuration,
  revision or identity changes supersede updates.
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
- Immutable evidence records effective/knowledge times; migration dates current heads only. New
  realtime IDs never inherit settlement. Absent/ambiguous settlement pauses reads, keeps history
  and rechecks daily until confirmed, resuming the period. Changed established settlement IDs hold
  settlement until [operator verification](platform-console.md) of both IDs; realtime changes need
  private review while live.
- Schema failures create no edition; values over 10x ceiling
  (`src/pyracast/metering/plausibility.py`) block plant updates. Both raise `market_response_changed`
  until success or a day after failure; transport, JSON and unpublished errors keep retry rules.
  Only a verified proposal matching the product attests a request's code. Directory lookups never
  clear resolved settlement IDs; omitted IDs leave settlement request EIC and match date empty,
  even after reconfirmation.

## Production plans
- Plant/unit EICs identify links across renumbering and reconnection when every intervening
  local revision holds that EIC, regardless of timestamps. Dated manual links win and check the
  dated catalogue on save/read: missing passes, ambiguity/failure blocks, contradictions block
  saving or mask covered days (and shadowed automatic links) until revoked.
- First-version plan (KGÜP) totals need one response or proven edition across units and pages.
  Unproven complete days count as received and allow rechecks without totals; empty replies stay
  unpublished. Partial failure keeps validated siblings eligible. Older pages never replace the last
  complete receipt.
- Invalid replies raise `market_response_changed` across retries/rechecks until a complete day
  arrives, the link changes or a day passes.
- `src/pyracast/metering/official_schedule_knowledge.py` orders per-plant decisions; dispatch
  publishes missed post-commit availability stamps.

## Checks
- Platform admins run read-only checks (one logical call per console permit, yielding to due work)
  with counts and fixed outcomes.
- `check_market_responses` compares realtime day, plan day and settlement month against current
  period and link records (latest eligible before `--stored-before DAY`); withheld receipts block
  older totals. `check_settlement_corrections` bounds settlement changes across reads, rereads
  three months past nightly runs and skips incomplete months.
