# EPİAŞ meter and plan data

`src/pyracast/metering/` owns market collection ([production-values.md](production-values.md)).

## Connecting a plant
- Plants sharing codes retain separate connections, approval, consent, restrictions and history.
- One shared directory per source serves workspaces: positives last six hours from retrieval;
  absence needs retrieval since request; misses share five-minute rechecks; new codes check
  settlement; incomplete replies decide nothing.
- Activation needs approval and fresh matches each 30s cycle (Settings polls), rechecking identity
  and consent under both edition locks; unverifiable receipts need reconfirmation
  ([plant-onboarding-and-approval](plant-onboarding-and-approval.md),
  [plant-trash-and-restore](plant-trash-and-restore.md)).
- Platform disconnects hold codes until resolved/replaced; live rechecks stay private. Only that
  meter retains omitted settlement IDs. Manual reviews check both directories; ambiguous reconnects
  (including holds) need operator choice and confirmation.
- PostgreSQL locks connections at read committed; knowledge advances per connection. Openings check
  prior revision evidence; absent settlement switches need recorded-actor activation. Updates need
  matching current revision evidence (incomplete histories may need repair before reconnecting).
  Repair forward.

## The shared market account
- One account serializes workspace requests. Missing/invalid credentials, 429 (Retry-After or
  default, ≥1 cycle) and 503 Retry-After pause it; revocation keeps pauses.
- Morning-due work (plans, yesterday's readings) goes first
  (`src/pyracast/metering/market_priority.py`); plan rechecks beat history.

## Meter readings
- Each provider, EIC, product, ID, scope, zone and hour contract shares one feed; feeds outlive
  plants. Fully withdrawn editions never count as newer; opening requests remaining 90 real-time
  days/12 settlement months. Projection pins receipts, skips equal complete snapshots, and serves
  reconnects, edits and withdrawn intervals from held answers.
- Istanbul time governs labels and 00:00–09:00 collection ([IRRADIANCE.md](../IRRADIANCE.md)).
  Nightly refreshes cover 7 days and 2 completed months (3 Mondays) unless acquired complete that
  night, repairing 31 older gaps newest-first. Sent pages count unless refused for credentials/429;
  three charged nights without valid replies open an incident; valid incomplete replies leave gaps
  (empty means unpublished, never zero). Ordinary checks get three attempts (pre-send aborts and
  lease loss keep retries); yesterday retries half-hourly until 08:55 (in-flight calls finish past
  09:00), older rolling days get three publication checks, settlement waits for scheduled runs and
  reopening restores unfinished checks.
- Acquisition logs sends, commits whole periods with permit settlement, stamps publications
  separately and recovers missing stamps/settlements without resending. Identical replies share an
  edition; conflicting revisions/lost hours quarantine while last admitted receipt stays
  projectable until replaced/withdrawn; only `withdraw_meter_edition` withdraws hours. Current
  directories attest request codes; omissions/ambiguities/contradictions pause feeds (keeping
  history and checks) until newer verified evidence arrives, with bounded omission rechecks
  regardless of nightly freshness. Pre-directory requests keep EIC/match date empty even after
  confirmation.
- **Meter periods** (`src/pyracast/metering/meter_periods.py`) span consecutive local revisions until
  local gaps or changed EIC, real-time or settlement ID (established, or confirmed retry's retained
  absent ID). Subscriptions freeze entry floors (90 real-time days; later of 12 completed months and
  366 settlement days) and project from production start. **Code runs**
  (`src/pyracast/metering/code_runs.py`) break only on local gaps or EIC changes; first connection
  updates compatible run-zero configurations in place, later runs append, and renumbering keeps
  configuration, entries and calibration.
- Immutable evidence records effective/knowledge times; new real-time IDs never inherit settlement.
  Missing/ambiguous settlement pauses reads, keeps history and rechecks daily; changed established
  settlement IDs hold settlement pending [operator verification](platform-console.md) of both IDs;
  real-time changes trigger private review and pause contradicted feeds. Lookups never clear
  resolved settlement IDs.
- Schema failures store no edition and open shared incidents; values over 10x ceiling
  (`src/pyracast/metering/plausibility.py`) fail only that projection. Both raise
  `market_response_changed` until resolved or one day passes.

## Production plans
- Plant/unit EICs keep links across renumbering and reconnection while every intervening local
  revision holds them, regardless of timestamps. Dated manual links win and check dated catalogues
  on save/read; misses pass, ambiguity/failure blocks, contradictions block save or mask covered
  days (including shadowed automatic links) until revoked.
- Console and workers share dated catalogues. Reconnects need fresh verification even under manual
  overrides; automatic discovery rechecks when overrides end. Console lookups spend one attempt early
  respecting pauses, budgets and incidents; interactive refusals return form errors.
- Complete unit-days commit independently by unit EIC and day; identical answers add a receipt,
  empty replies stay unpublished, and invalid or conflicting replies quarantine and keep
  `official_schedule_incidents` open across retries, rechecks and link changes until a validated
  receipt arrives.
- Plants check membership and capacity independently. First-version KGÜP totals need one response or
  proven common revision across units/pages; unproven complete days store withheld receipts with
  edition links, allowing rechecks without totals. Sibling failures keep committed editions without
  partial receipts; retries reuse them. Newer editions retry; legacy snapshots stay private.
- `retrieved_at` marks provider observation; `ScheduleKnowledge.available_at` gates private
  visibility/screen times; `src/pyracast/metering/official_schedule_knowledge.py` orders per-plant
  decisions by `sequence`. Dispatch publishes missed availability stamps; rechecks need fresh
  observation.

## Checks
- Platform admins run read-only checks (one logical call per permit), yielding to due work with
  counts and fixed outcomes.
- `check_market_responses` compares real-time, plan and settlement periods with current period/link
  records (latest before `--stored-before DAY`); withheld receipts block older totals.
  `check_settlement_corrections` bounds settlement changes across reads, rereading three months past
  nightly runs and skipping empty months.
