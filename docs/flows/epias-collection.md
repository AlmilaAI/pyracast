# EPİAŞ meter and plan data

`src/pyracast/metering/` owns market collection.
[production-values.md](production-values.md) says which reading counts.

## Connecting a plant
- Workspace administrators confirm the registered name of one unrestricted realtime match with at most
  one settlement result. Only local evidence governs approval and confirmation; workspace versions
  cover visible state, receipts identify submissions and private evidence pins code, name and IDs.
- One complete platform directory per source serves all workspaces: positives last six hours
  from acquisition, absence requires acquisition since the request, earlier misses share a five-minute
  recheck, newly listed codes check settlement and incomplete answers decide nothing.
- Withdrawal ends consent; changed or lost matches replace offers; equivalent checks, delayed
  refreshes and learned settlement IDs preserve consent. Pending retries pause activation;
  manual refusal alone keeps matching offers.
- PostgreSQL permits one enabled or held connection per code. Approved confirmations connect next
  cycle (30 s; Settings refreshes every 30 s), checking both current editions under lock. Blocked
  confirmations wait outside the batch, keeping service and consent across administrator changes.
- Restore rechecks the interrupted code; only an equivalent first match preserves consent. Changed
  evidence, absence or ambiguity ends it across retries and restorations; activation needs approval.
- Platform disconnects hold codes until resolution or replacement; live rechecks stay private while
  collection continues. Omitted settlement IDs carry only for that meter. Manual reviews use
  both directories; ambiguous reconnects require operator selection and confirmation, including
  held codes.

## The shared market account
- One account serializes requests across workspaces. Missing/invalid credentials, 429 (at least one
  cycle; Retry-After or default) and 503 with Retry-After pause it; mid-request revocation preserves
  pauses.
- Morning-due work (plans, yesterday's readings) goes first (`src/pyracast/metering/market_priority.py`).

## Meter readings
- Each provider, EIC, product, numeric ID, public scope, zone and hour contract shares one feed.
  First subscription opens 90 completed real-time days or 12 full settlement months; collection
  outlives the last plant. Reconnecting or editing active feeds projects held answers only.
- Istanbul time governs market labels and midnight–09:00 collection ([IRRADIANCE.md](../IRRADIANCE.md)).
  Nightly work refreshes seven days and two completed months (three on Mondays) and repairs up to 31
  older gaps newest first. Sent pages count unless refused for credentials or rate limits; three
  charged nights without a valid answer open an incident, while valid incomplete answers leave visible
  gaps. Ordinary checks allow three attempts; yesterday retries half-hourly through 08:55, in-flight
  calls finish after nine, older rolling days allow three publication checks and settlement waits for
  scheduled collection. Reopening restores unfinished checks.
- Acquisition logs sends before transmission and commits whole days/months with permit settlement;
  publication stamps commit separately and reconciliation recovers missing stamps or unfinished
  settlements without another call. Identical answers share an edition; conflicting revisions and lost
  hours stay quarantined; only confirmed `withdraw_meter_edition` notices withdraw hours. Current
  shared directory editions attest request codes; unmatched identities leave EIC and match date
  empty.
- **Meter periods** (`src/pyracast/metering/meter_periods.py`) span consecutive revisions until gaps,
  intervening holders or changed EIC, realtime ID or established settlement ID. Subscriptions freeze
  entry floors per product (90 days realtime; later of oldest of 12 completed months and 366 days
  settlement) and project only eligible hours from production start. **Code runs**
  (`src/pyracast/metering/code_runs.py`) break only on gaps, EIC changes or intervening holders; first
  connection updates a compatible run-zero configuration in place, later runs append configurations
  and renumbering keeps configuration, entries and calibration.
- Immutable evidence records effective and knowledge times; new realtime IDs never inherit settlement.
  Missing or ambiguous settlement pauses reads, keeps history and rechecks daily; changed
  established settlement IDs hold settlement until [operator verification](platform-console.md) of
  both IDs, while realtime changes need private review. Directory lookups never clear resolved
  settlement IDs.
- Schema failures create no edition and open shared incidents; values over 10x the dated ceiling
  (`src/pyracast/metering/plausibility.py`) fail only that plant's projection. Both raise
  `market_response_changed` until resolved or a day passes.

## Production plans
- Plant and unit EICs identify links across renumbering and reconnection. Dated manual links win
  and check the dated catalogue on save or read; missing entries pass, ambiguity/failure
  blocks the operation; contradictions block saving or mask covered days until revocation,
  including shadowed automatic links.
- First-version plan (KGÜP) totals require one response or proven edition across units and pages.
  Unproven complete days count as received and allow rechecks without totals; empty responses stay
  unpublished. Partial failure keeps validated linked siblings eligible; older pages never
  replace the last complete receipt.
- Invalid responses raise `market_response_changed` across retries/rechecks until a complete day
  arrives, the link changes or a day passes.
- `src/pyracast/metering/official_schedule_knowledge.py` orders per-plant decisions; dispatch
  publishes missed post-commit availability stamps.

## Checks
- Platform administrators run read-only checks, one logical call per console permit, yielding to due
  work with counts and fixed outcomes.
- `check_market_responses` compares realtime day, plan day and settlement month against current
  meter-period and plan-link records (latest eligible before `--stored-before DAY`); withheld receipts
  block older totals. `check_settlement_corrections` bounds settlement-hour changes across reads,
  rereads three months beyond nightly collection and skips months without stored hours (incomplete).
