# EPİAŞ meter and plan data

`src/pyracast/metering/` owns market collection; [production-values.md](production-values.md) defines
which reading counts.

## Connecting a plant
- One shared directory per source serves all workspaces: positives last six hours from acquisition,
  absence requires acquisition since the request, misses share a five-minute recheck, new codes check
  settlement and incomplete answers decide nothing.
- PostgreSQL allows one enabled or held connection per code. Approved confirmations connect on the
  next 30-second cycle, which Settings polls, under lock against current editions. Blocked
  confirmations wait outside the batch without losing service or consent across administrator
  changes. See [plant-onboarding-and-approval](plant-onboarding-and-approval.md) for code
  confirmation and [plant-trash-and-restore](plant-trash-and-restore.md) for restore checks.
- Platform disconnects hold codes until resolved or replaced; live rechecks stay private during
  collection. Omitted settlement IDs carry only on that meter. Manual reviews use both directories;
  ambiguous reconnects (including held codes) need operator selection and confirmation.

## The shared market account
- One account serializes requests across workspaces. Missing or invalid credentials, HTTP 429 (at
  least one cycle, using Retry-After or default) and HTTP 503 with Retry-After pause it;
  mid-request revocation keeps pauses.
- Morning-due work (plans and yesterday's readings) goes first
  (`src/pyracast/metering/market_priority.py`); plan rechecks beat history.

## Meter readings
- Each provider, EIC, product, numeric ID, public scope, zone and hour contract shares one feed.
  Opening seeds promoted non-withdrawn editions and requests remaining 90 real-time days or 12
  settlement months; feeds outlive the last plant. Projection pins receipts, skips equal complete
  snapshots and serves reconnects or edits from held answers.
- Istanbul time governs labels and 00:00–09:00 collection ([IRRADIANCE.md](../IRRADIANCE.md)).
  Nightly work refreshes seven days and two completed months (three on Mondays) unless completely
  acquired that night, repairing 31 older gaps newest first. Sent pages count unless refused for credentials
  or rate limits; three charged nights without valid answers open an incident; incomplete valid
  answers leave gaps. Ordinary checks allow three attempts; yesterday retries half-hourly through
  08:55, in-flight calls finish after 09:00, older rolling days get three publication checks and
  settlement waits for scheduled runs. Reopening restores unfinished checks.
- Acquisition logs sends before transmission and commits whole days and months with permit
  settlement; publication stamps commit separately, and reconciliation recovers missing stamps and
  unfinished settlements without resending. Identical answers share an edition; conflicting
  revisions and lost hours stay quarantined; only confirmed `withdraw_meter_edition` notices withdraw
  hours. Current shared directory editions attest request codes; verified omissions, ambiguities or
  contradictions block new public acquisitions for the affected feed while keeping held history until
  newer verified evidence arrives, and requests before any directory edition leave EIC and match date
  empty even after later confirmation.
- **Meter periods** (`src/pyracast/metering/meter_periods.py`) span consecutive revisions until gaps,
  intervening holders or changed EIC, real-time ID or established settlement ID. Subscriptions freeze
  per-product entry floors (90 days real-time; later of oldest of 12 completed months and 366 days
  settlement) and project eligible hours from production start. **Code runs**
  (`src/pyracast/metering/code_runs.py`) break only on gaps, EIC changes or intervening holders;
  first connection updates compatible run-zero configurations in place, later runs append, and
  renumbering keeps configuration, entries and calibration.
- Immutable evidence records effective and knowledge times; new real-time IDs never inherit
  settlement. Missing or ambiguous settlement pauses reads, keeps history and rechecks daily;
  changed established settlement IDs hold settlement pending [operator verification](platform-console.md)
  of both IDs; real-time changes need private review while service continues. Lookups never clear
  resolved settlement IDs.
- Schema failures create no edition and open shared incidents; values above ten times the dated
  ceiling (`src/pyracast/metering/plausibility.py`) fail only that plant's projection. Both raise
  `market_response_changed` until resolved or one day passes.

## Production plans
- Plant and unit EICs identify links across renumbering and reconnection. Dated manual links win and
  check dated catalogues on save or read; missing entries pass, ambiguity or failure blocks, and
  contradictions block save or mask covered days (including shadowed automatic links) until revoked.
- The console and workers share dated catalogues. Reconnects need fresh verification, including
  during manual overrides; automatic discovery rechecks when overrides end. Console lookups may spend
  a catalogue's next attempt early respecting pauses, budgets and incidents; interactive refusals
  return form errors.
- Complete unit-days commit independently by unit EIC and day; identical answers add a receipt,
  conflicting revisions enter quarantine and empty replies stay unpublished.
- Plants check membership and capacity independently. First-version KGÜP totals need one response or
  proven common revision across units and pages; unproven complete days save a withheld receipt with
  edition links and allow rechecks without totals. Sibling failures keep committed unit editions
  without partial receipts; retries reuse them. Newer editions trigger another attempt; legacy
  snapshots stay private.
- `retrieved_at` records provider observation time; `ScheduleKnowledge.available_at` gates private
  visibility and screen times; `src/pyracast/metering/official_schedule_knowledge.py` orders
  per-plant decisions by `sequence`. Dispatch publishes missed availability stamps. Rechecks need
  fresh observation for that request.

## Checks
- Platform administrators run read-only checks (one logical call per console permit), yielding to due
  work with counts and fixed outcomes.
- `check_market_responses` compares real-time day, plan day and settlement month against current
  period and link records (latest before `--stored-before DAY`); withheld receipts block older
  totals. `check_settlement_corrections` bounds settlement changes across reads, rereads three
  months past nightly collection, skipping months without stored hours.
