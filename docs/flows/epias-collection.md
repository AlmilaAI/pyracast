# EPİAŞ meter and plan data

`src/pyracast/metering/` owns market collection ([production-values.md](production-values.md)).

## Connecting a plant
- Plants sharing codes retain separate connections, approval, consent, restrictions and history.
- Shared source directories confirm matches for six hours. Absence requires retrieval since
  request. Misses share five-minute rechecks. New codes check settlement. Ignore incomplete
  replies, including losses exceeding both 20 keyed plants and half. Accept blank codes/names.
- Busy regions yield. Two blocked full directory passes per request or connection revision
  flag metering until applied, superseded, ineligible or confirmed current by both directories.
  Interim retries never count.
- Activation needs approval and fresh matches each 30s cycle (Settings polls), rechecking identity
  and consent under both edition locks; unverifiable receipts need reconfirmation
  ([plant-onboarding-and-approval](plant-onboarding-and-approval.md),
  [plant-trash-and-restore](plant-trash-and-restore.md)).
- Platform disconnects hold codes until resolved/replaced; live rechecks stay private. Screens hide a
  held meter's readings; forecasts keep learning from those stored until the code is removed. Only
  that meter retains omitted settlement IDs. Manual reviews check both directories; ambiguous reconnects
  (including holds) need operator choice and confirmation.

## The shared market account
- One account serializes requests; refusals or outages pause all (`refusal_pause`,
  `src/pyracast/metering/market_admission.py`); revocation keeps pauses.
- `RateLimit-*` states 60 calls/min per service by IP (27 Dec 2026); under ten left, scheduled
  calls wait (`pause_scheduled`), leaving the rest for console checks.
- **Refusals:** stated absence answers; refused readings, empty lists and errors retry in window
  unless changed; refused sign-ins back off 15 min, doubling to 2 h.
- Priority (`src/pyracast/metering/market_priority.py`): plans/yesterday, nightly checks (newest
  first by rank), rechecks, history. `deliver_meter_period` batches night checks and history up to
  allowance, yielding to forecasts, updates and console.

## Meter readings
- Each provider, EIC, product, ID, scope, zone and hour contract shares one feed; feeds outlive
  plants. Opening requests remaining 90 real-time days/12 settlement months. Held answers serve
  reconnects and edits. Only `withdraw_meter_edition` withdraws hours; they wait for a new answer.
  Fully withdrawn editions never count.
- Istanbul time governs labels and 00:00–09:00 collection ([IRRADIANCE.md](../IRRADIANCE.md)).
  Nightly refreshes cover 7 days and 2 completed months (3 Mondays) unless acquired complete that
  night, repairing 31 older gaps newest-first. Sent pages count unless refused for credentials/429;
  three charged nights without valid replies open an incident; valid incomplete replies leave gaps
  (empty means unpublished, never zero). Ordinary and older rolling checks get
  three tries; yesterday retries half-hourly to 08:55, from 02:00 if only 21:00–24:00 lacks;
  settlement awaits schedules.
- Acquisition commits whole periods and recovers missing stamps/settlements without resending. Identical replies share an
  edition; conflicting revisions/lost hours quarantine while last admitted receipt stays
  projectable. Directory omissions/ambiguities/contradictions pause feeds until newer verified
  evidence arrives.
- **Meter periods** (`src/pyracast/metering/meter_periods.py`) span consecutive local revisions until
  local gaps or changed EIC, real-time or settlement ID (established, or confirmed retry's retained
  absent ID). Subscriptions project from production start. **Code runs**
  (`src/pyracast/metering/code_runs.py`) break only on local gaps or EIC changes; renumbering
  keeps configuration and entries.
- Immutable evidence records effective/knowledge times; new real-time IDs never inherit settlement.
  Missing/ambiguous settlement pauses reads, keeps history and rechecks daily; changed established
  settlement IDs hold settlement pending [operator verification](platform-console.md) of both IDs;
  real-time changes trigger private review.
- Stored negatives within 0.5% of ceiling read as zero, larger negatives as missing.
- Schema failures, including a different plant ID under either spelling, store no edition and open
  shared incidents; values over 10x ceiling (`src/pyracast/metering/plausibility.py`) fail only that
  projection. Both raise
  `market_response_changed` until resolved or one day passes.

## Production plans
- Missing matches and provider failures retry daily without alerts. Ambiguity needs review.
- Plant/unit EICs keep links across renumbering and reconnection while every intervening local
  revision holds them. Dated manual links win and check dated catalogues
  on save/read; misses pass, ambiguity/failure blocks, contradictions block save or mask covered
  days (including shadowed automatic links) until revoked.
- Reconnects need fresh verification even under manual overrides.
- Complete unit-days commit independently by unit EIC and day; identical answers add a receipt,
  empty replies stay unpublished, and invalid or conflicting replies quarantine and keep
  `official_schedule_incidents` open until a validated receipt arrives.
- Until first completion, only catalogues retrieved after Istanbul delivery day settle omissions.
- Past months (`src/pyracast/metering/plan_months.py`) preserve daily identity proofs and editions.
  Monthly replies must repeat every held day. Request missing days and retries individually.
- EPİAŞ names no revision, so several
  units or pages give no KGÜP total; withheld
  receipts allow rechecks. A stored day takes a newer
  shared edition without another request.
- `retrieved_at` marks provider observation; `ScheduleKnowledge.available_at` gates private
  visibility/screen times; `src/pyracast/metering/official_schedule_knowledge.py` orders per-plant
  decisions by `sequence`.

## Market prices
- Day-ahead (`interim-mcp` never read) and paired SMF/direction collect published days outside
  08:30–09:20 (`src/pyracast/metering/market_prices.py`); 09:00–20:00 stays for unpublished
  day-ahead days. Missing day-ahead leads; SMF/direction precedes meter history through current and
  prior months, then alternates older months with history, re-reading held months once from the
  16th.

## Checks
- Platform admins run read-only checks that yield to due work.
- `check_market_responses` compares real-time, plan and settlement periods with current period/link
  records (latest before `--stored-before DAY`).
  `check_settlement_corrections` bounds settlement changes across reads.
