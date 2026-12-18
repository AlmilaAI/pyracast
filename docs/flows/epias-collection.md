# EPİAŞ meter and plan data

`src/pyracast/metering/` owns market collection; [production-values.md](production-values.md) defines which reading counts.

## Connecting a plant
- Workspace admins confirm the registered name of one unrestricted realtime match with <=1 settlement result. Local evidence drives approval/confirmation; versions cover visible state, receipts identify submissions and private evidence pins code, name and IDs.
- One shared directory per source serves all workspaces: positives last 6 h from acquisition, absence requires acquisition since request, misses share a 5-min recheck, new codes check settlement and incomplete answers decide nothing.
- Withdrawal ends consent; changed/lost matches replace offers; equivalent checks, delayed refreshes and learned settlement IDs keep it. Pending retries pause activation; manual refusal alone keeps matching offers.
- PostgreSQL allows one enabled/held connection per code. Approved confirmations connect next cycle (30 s; Settings polls every 30 s) under lock against current editions. Blocked confirmations wait outside the batch without losing service/consent across admin changes.
- Restore rechecks interrupted codes; only an equivalent first match keeps consent. Changed, missing or ambiguous evidence ends it across retries/restores; activation needs approval.
- Platform disconnects hold codes until resolved/replaced; live rechecks stay private during collection. Omitted settlement IDs carry only on that meter. Manual reviews use both directories; ambiguous reconnects (including held codes) need operator selection and confirmation.

## The shared market account
- One account serializes requests across workspaces. Missing/invalid credentials, 429 (>=1 cycle; Retry-After or default) and 503 with Retry-After pause it; mid-request revocation keeps pauses.
- Morning-due work (plans, yesterday's readings) goes first (`src/pyracast/metering/market_priority.py`); plan rechecks beat history.

## Meter readings
- Each provider, EIC, product, numeric ID, public scope, zone and hour contract shares 1 feed. First subscription opens 90 completed realtime days or 12 full settlement months; collection outlives the last plant. Reconnecting/editing active feeds projects held answers only.
- Istanbul time governs market labels and 00:00–09:00 collection ([IRRADIANCE.md](../IRRADIANCE.md)). Nightly work refreshes 7 days and 2 completed months (3 Mondays) and repairs <=31 older gaps newest-first. Sent pages count unless refused for credentials/rate limits; 3 charged nights without valid answers open an incident; valid incomplete answers leave visible gaps. Ordinary checks allow 3 attempts; yesterday retries half-hourly through 08:55, in-flight calls finish after 09:00, older rolling days allow 3 publication checks, settlement waits for scheduled collection. Reopening restores unfinished checks.
- Acquisition logs sends pre-transmission and commits whole days/months with permit settlement; publication stamps commit separately; reconciliation recovers missing stamps/unfinished settlements without resending. Identical answers share an edition; conflicting revisions/lost hours stay quarantined; only confirmed `withdraw_meter_edition` notices withdraw hours. Current shared directory editions attest request codes; unmatched identities leave EIC/match date empty even after reconfirmation.
- **Meter periods** (`src/pyracast/metering/meter_periods.py`) span consecutive revisions until gaps, intervening holders or changed EIC/realtime/established settlement ID. Subscriptions freeze per-product entry floors (90d realtime; later of oldest of 12 completed months and 366d settlement) and project eligible hours from production start. **Code runs** (`src/pyracast/metering/code_runs.py`) break only on gaps, EIC changes or intervening holders; first connection updates compatible run-zero configurations in place, later runs append; renumbering keeps configuration, entries and calibration.
- Immutable evidence records effective/knowledge times; new realtime IDs never inherit settlement. Missing/ambiguous settlement pauses reads, keeps history and rechecks daily; changed established settlement IDs hold settlement pending [operator verification](platform-console.md) of both IDs; realtime changes need private review while service continues. Lookups never clear resolved settlement IDs.
- Schema failures create no edition and open shared incidents; values >10x the dated ceiling (`src/pyracast/metering/plausibility.py`) fail only that plant's projection. Both raise `market_response_changed` until resolved or 1 day passes.

## Production plans
- Plant/unit EICs identify links across renumbering/reconnection. Dated manual links win and check dated catalogues on save/read; missing entries pass, ambiguity/failure blocks, contradictions block save or mask covered days (including shadowed automatic links) until revoked.
- Console/workers share dated catalogues. Reconnects need fresh verification (including during manual overrides); automatic discovery rechecks when overrides end. Console lookups may spend a catalogue's next attempt early respecting pauses, budgets and incidents; interactive refusals return form errors.
- Complete unit-days commit independently by unit EIC and day; identical answers add a receipt, conflicting revisions enter quarantine, empty replies stay unpublished.
- Plants check membership/capacity independently. First-version KGÜP totals need 1 response or proven common revision across units/pages; unproven complete days save a withheld receipt with edition links and allow rechecks without totals. Sibling failures keep committed unit editions without partial receipts; retries reuse them. Newer editions trigger another attempt; legacy snapshots stay private.
- `retrieved_at` records provider observation time; `ScheduleKnowledge.available_at` gates private visibility/screen times; `src/pyracast/metering/official_schedule_knowledge.py` orders per-plant decisions by `sequence`. Dispatch publishes missed availability stamps. Rechecks need fresh observation for that request.

## Checks
- Platform admins run read-only checks (1 logical call per console permit), yielding to due work with counts and fixed outcomes.
- `check_market_responses` compares realtime day, plan day and settlement month against current period/link records (latest before `--stored-before DAY`); withheld receipts block older totals. `check_settlement_corrections` bounds settlement changes across reads, rereads 3 months past nightly collection and skips months without stored hours (incomplete).
