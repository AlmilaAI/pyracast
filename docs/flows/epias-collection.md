# EPİAŞ meter and plan data

`src/pyracast/metering/` owns market collection ([production-values.md](production-values.md)).

## Connecting a plant
- Plants sharing codes retain separate connections, approval, consent, restrictions and history.
- One shared directory per source serves workspaces: positives last six hours from retrieval;
  absence needs retrieval since request; misses share five-minute rechecks; new codes check
  settlement. Incomplete replies decide nothing, including directories that lost over 20 keyed
  plants and more than half. Blank codes and names are accepted.
- Activation needs approval and fresh matches each 30s cycle (Settings polls), rechecking identity
  and consent under both edition locks; unverifiable receipts need reconfirmation
  ([plant-onboarding-and-approval](plant-onboarding-and-approval.md),
  [plant-trash-and-restore](plant-trash-and-restore.md)).
- Platform disconnects hold codes until resolved/replaced; live rechecks stay private. Screens hide a
  held meter's readings; forecasts keep learning from those stored until the code is removed. Only
  that meter retains omitted settlement IDs. Manual reviews check both directories; ambiguous reconnects
  (including holds) need operator choice and confirmation.
- PostgreSQL locks connections at read committed; knowledge advances per connection.

## The shared market account
- One account serializes workspace requests. A refusal pauses all of them when the answer arrives
  (`refusal_pause` in `src/pyracast/metering/market_admission.py`): missing/invalid credentials, 403 and
  answers that are not the service's own 15 minutes, 429 for Retry-After (default 15 minutes, ≥30
  seconds), 5xx, timeouts and lost connections 60 seconds or a longer Retry-After. Revocation keeps
  pauses. 429 and credentials cost a piece no attempt. A console check waits up to ten seconds for the
  running request, never for a pause.
- **Refusals:** a stated absence answers the current request. Refused readings, empty lists and
  answers declaring errors are tried again within the job's window unless the response changed.
  A refused sign-in is tried again after 15 minutes, doubling to two hours.
- Morning-due work (plans, yesterday's readings) goes first
  (`src/pyracast/metering/market_priority.py`); plan rechecks beat history.

## Meter readings
- Each provider, EIC, product, ID, scope, zone and hour contract shares one feed; feeds outlive
  plants. Opening requests remaining 90 real-time days/12 settlement months. Held answers serve
  reconnects and edits. Only `withdraw_meter_edition` withdraws hours; they wait for a new answer.
  Fully withdrawn editions never count.
- Istanbul time governs labels and 00:00–09:00 collection ([IRRADIANCE.md](../IRRADIANCE.md)).
  Nightly refreshes cover 7 days and 2 completed months (3 Mondays) unless acquired complete that
  night, repairing 31 older gaps newest-first. Sent pages count unless refused for credentials/429;
  three charged nights without valid replies open an incident; valid incomplete replies leave gaps
  (empty means unpublished, never zero). Ordinary checks get three attempts; yesterday retries half-hourly
  until 08:55, older rolling days get three publication checks and
  settlement waits for scheduled runs. The first try of a settled month asks for one page; an answer
  that does not hold up is tried again in pages of 100, and so is every month after it until the worker
  restarts.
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
- Editions keep negative hours; within 0.5% of the ceiling they read as zero, larger ones as missing.
- Schema failures, including a different plant ID under either spelling, store no edition and open
  shared incidents; values over 10x ceiling (`src/pyracast/metering/plausibility.py`) fail only that
  projection. Both raise
  `market_response_changed` until resolved or one day passes.

## Production plans
- A missing market-unit match is checked again daily in spare market capacity, without an alert
  or a console review step. Searches share the day's catalogues. Searches stopped by a provider
  failure also return daily. Ambiguous identities require review.
- Plant/unit EICs keep links across renumbering and reconnection while every intervening local
  revision holds them, regardless of timestamps. Dated manual links win and check dated catalogues
  on save/read; misses pass, ambiguity/failure blocks, contradictions block save or mask covered
  days (including shadowed automatic links) until revoked.
- Reconnects need fresh verification even under manual overrides.
- Complete unit-days commit independently by unit EIC and day; identical answers add a receipt,
  empty replies stay unpublished, and invalid or conflicting replies quarantine and keep
  `official_schedule_incidents` open across retries, rechecks and link changes until a validated
  receipt arrives.
- EPİAŞ names no revision, so several
  units or pages give no KGÜP total: screens and mails of such a plant carry no KGÜP figure, and withheld
  receipts with edition links allow rechecks. Sibling failures keep committed editions; retries
  reuse them. A stored day takes a newer shared edition without another request.
- `retrieved_at` marks provider observation; `ScheduleKnowledge.available_at` gates private
  visibility/screen times; `src/pyracast/metering/official_schedule_knowledge.py` orders per-plant
  decisions by `sequence`.

## Day-ahead prices
- One final hourly price serves all plants; the provisional `interim-mcp` is never read.
  Reads run 09:00–20:00. A missing newest day goes first, due 15:30, then 20:00;
  history takes idle turns. Corrections add rows.

## Checks
- Platform admins run read-only checks that yield to due work.
- `check_market_responses` compares real-time, plan and settlement periods with current period/link
  records (latest before `--stored-before DAY`).
  `check_settlement_corrections` bounds settlement changes across reads.
