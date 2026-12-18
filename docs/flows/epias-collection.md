# EPİAŞ meter and plan data

`src/pyracast/metering/` owns market collection ([production-values.md](production-values.md)).

## Connecting a plant
- Plants sharing codes retain separate connections, approval, consent, restrictions and history.
- One shared directory per source serves workspaces: positives last six hours from retrieval;
  absence needs retrieval since request; misses share five-minute rechecks; new codes check
  settlement; incomplete replies decide nothing.
- Activation needs approval and fresh matches each 30s cycle (Settings polls), rechecking identity
  and consent under both edition locks; unverifiable receipts need reconfirmation (see
  [plant-onboarding-and-approval](plant-onboarding-and-approval.md) and
  [plant-trash-and-restore](plant-trash-and-restore.md)).
- Platform disconnects hold codes until resolved or replaced; live rechecks stay private. Only that
  meter retains omitted settlement IDs. Manual reviews check both directories; ambiguous reconnects
  (including holds) need operator choice and confirmation.
- PostgreSQL locks connections at read committed; knowledge advances per connection. Openings check
  prior revision evidence; absent settlement switches need activation by a recorded actor. Updates
  need matching current revision evidence (incomplete histories may need repair before reconnection).
  Repair forward.

## The shared market account
- One account serializes workspace requests. Missing/invalid credentials, 429 (Retry-After or
  default, ≥1 cycle) and 503 with Retry-After pause it; revocation keeps pauses.
- Morning-due work (plans, yesterday's readings) goes first
  (`src/pyracast/metering/market_priority.py`); plan rechecks beat history.

## Meter readings
- Each provider, EIC, product, ID, public scope, zone and hour contract shares one feed. Opening
  excludes fully withdrawn editions before selecting promoted winners, requesting remaining 90
  real-time days/12 settlement months; feeds outlive plants. Projection pins receipts, skips equal
  complete snapshots and serves reconnects/edits from held answers.
- Istanbul time governs labels and 00:00–09:00 collection ([IRRADIANCE.md](../IRRADIANCE.md)).
  Nightly refreshes cover seven days and two completed months (three Mondays) unless acquired
  complete that night, repairing 31 older gaps newest-first. Sent pages count unless refused for
  credentials or 429; three charged nights without valid replies open an incident; valid incomplete
  replies leave gaps. Ordinary checks get three attempts; yesterday retries half-hourly until 08:55
  (in-flight calls finish past 09:00), older rolling days get three publication checks, settlement
  waits for scheduled runs, and reopening restores unfinished checks.
- Acquisition logs sends, commits whole periods with permit settlement, stamps publications
  separately and recovers missing stamps/settlements without resending. Identical replies share an
  edition; conflicting revisions/lost hours quarantine while the last admitted receipt stays
  projectable until replaced/withdrawn; only `withdraw_meter_edition` withdraws hours. Current
  directories attest request codes; omissions/ambiguities/contradictions pause feeds (keeping
  history, preserving checks) until newer verified evidence arrives, with bounded omission rechecks
  regardless of nightly freshness. Pre-directory requests keep EIC/match date empty even after
  confirmation.
- **Meter periods** (`src/pyracast/metering/meter_periods.py`) span consecutive local revisions until
  local gaps or changed EIC, real-time ID or settlement ID (established, or a confirmed retry's
  retained absent ID). Subscriptions freeze entry floors (90 real-time days; later of 12 completed
  months and 366 settlement days) and project from production start. **Code runs**
  (`src/pyracast/metering/code_runs.py`) break only on local gaps or EIC changes; first connection
  updates compatible run-zero configurations in place, later runs append, and renumbering keeps
  configuration, entries and calibration.
- Immutable evidence records effective/knowledge times; new real-time IDs never inherit settlement.
  Missing/ambiguous settlement pauses reads, keeps history and rechecks daily; changed established
  settlement IDs hold settlement pending [operator verification](platform-console.md) of both IDs;
  real-time changes trigger private review and pause the contradicted feed. Lookups never clear
  resolved settlement IDs.
- Schema failures store no edition and open shared incidents; values over 10x ceiling
  (`src/pyracast/metering/plausibility.py`) fail only that projection. Both raise
  `market_response_changed` until resolved or one day passes.

## Production plans
- Plant and unit EICs keep links across renumbering and reconnection when every intervening local
  revision holds it, regardless of timestamps. Dated manual links win and check dated catalogues on
  save/read; misses pass, ambiguity/failure blocks, and contradictions block save or mask covered
  days (including shadowed automatic links) until revoked.
- Console and workers share dated catalogues. Reconnects need fresh verification even under manual
  overrides; automatic discovery rechecks when overrides end. Console lookups spend one attempt early
  respecting pauses, budgets and incidents; interactive refusals return form errors.
- Complete unit-days commit independently by unit EIC and day; identical answers add a receipt,
  conflicting revisions quarantine and empty replies stay unpublished.
- Plants check membership and capacity independently. First-version KGÜP totals need one response or
  proven common revision across units/pages; unproven complete days store a withheld receipt with
  edition links and allow rechecks without totals. Sibling failures keep committed editions without
  partial receipts; retries reuse them. Newer editions retry; legacy snapshots stay private.
- `retrieved_at` records provider observation; `ScheduleKnowledge.available_at` gates private
  visibility and screen times; `src/pyracast/metering/official_schedule_knowledge.py` orders
  per-plant decisions by `sequence`. Dispatch publishes missed availability stamps. Rechecks need
  fresh observation.

## Checks
- Platform admins run read-only checks (one logical call per permit), yielding to due work with
  counts and fixed outcomes.
- `check_market_responses` compares real-time day, plan day and settlement month with current
  period/link records (latest before `--stored-before DAY`); withheld receipts block older totals.
  `check_settlement_corrections` bounds settlement changes across reads, rereading three months past
  nightly collection and skipping empty months.
