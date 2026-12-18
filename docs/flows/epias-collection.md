# EPİAŞ meter and plan data

`src/pyracast/metering/` owns market collection; [production-values.md](production-values.md) defines which reading counts.

## Connecting a plant
- Workspace admins confirm the registered name of one unrestricted realtime match with at most one settlement result. Local evidence drives approval/confirmation; versions cover visible state, receipts identify submissions and private evidence pins code, name and IDs.
- One shared directory per source serves all workspaces: positives last 6 h, absence requires acquisition since the request, misses share a 5-min recheck, new codes check settlement and incomplete answers decide nothing.
- Withdrawal ends consent; changed/lost matches replace offers; equivalent checks, delayed refreshes and learned settlement IDs keep it. Pending retries pause activation; manual refusal alone keeps offers.
- PostgreSQL allows one enabled/held connection per code. Approved confirmations connect next cycle (30 s; Settings polls every 30 s) under lock against current editions. Blocked confirmations wait outside the batch without losing service or consent across admin changes.
- Restore rechecks interrupted codes; only an equivalent first match keeps consent. Changed, missing or ambiguous evidence ends it across retries/restores; activation needs approval.
- Platform disconnects hold codes until resolved/replaced; live rechecks stay private during collection. Omitted settlement IDs carry only on the same meter. Manual reviews use both directories; ambiguous reconnects (including held codes) need operator selection and confirmation.

## The shared market account
- One account serializes requests across workspaces. Missing/invalid credentials, 429 (at least one cycle; Retry-After or default) and 503 with Retry-After pause it; mid-request revocation keeps pauses.
- Morning-due work (plans, yesterday's readings) goes first (`src/pyracast/metering/market_priority.py`); plan rechecks beat history.

## Meter readings
- Market days use Istanbul time ([IRRADIANCE.md](../IRRADIANCE.md)); nightly windows are region-local. Settlement arrives next month; empty means unpublished, never zero. Partial/empty rereads keep complete days.
- Nightly jobs retry half-hourly until 09:00 local (including lost claims), moving cutoff retries to 08:55 or later pause/lease expiry; leases ending within one cycle skip that attempt. Dispatch sends one job per cycle (~10 in the last 5 min); pre-send lease loss keeps retries. At 09:00 open jobs fail; in-flight answers store.
- Collection logs sends pre-transmission and commits whole days/months with permit settlement; availability commits separately. Reconciliation recovers missing stamps/updates without resending. Binning, erasure and authority changes keep answers; configuration, revision or identity changes supersede updates.
- Identical answers share an edition; conflicting revisions and lost hours stay quarantined; only confirmed `withdraw_meter_edition` notices withdraw hours.
- Collection, repair, selection and outages follow the **meter period** (`src/pyracast/metering/meter_periods.py`). Gaps, intervening holders or changed EIC/realtime/established settlement ID start a new period, hiding older readings and backfilling 90 realtime days / 12 settlement months (skipping complete periods). Superseded jobs free initial slots.
- Configurations, entries and calibration follow the **code run** (`src/pyracast/metering/code_runs.py`), broken only by gaps, EIC changes or intervening holders. First connection updates run-zero configurations in place (`src/pyracast/metering/plant_codes.py`); later runs append. Renumbering keeps configuration, entries and calibration.
- Immutable evidence records effective/knowledge times; migration dates current heads only. New realtime IDs never inherit settlement. Missing/ambiguous settlement pauses reads, keeps history and rechecks daily. Changed established settlement IDs hold settlement pending [operator verification](platform-console.md) of both IDs; realtime changes need private review while service continues.
- Schema failures create no edition; values over 10x the dated ceiling (`src/pyracast/metering/plausibility.py`) block updates. Both raise `market_response_changed` until success or a day later; transport/JSON/unpublished errors keep retry rules. Only verified matching proposals attest request codes. Lookups never clear resolved settlement IDs; omitted IDs leave settlement EIC/match date empty even after reconfirmation.

## Production plans
- Plant/unit EICs identify links across renumbering/reconnection. Dated manual links win and check dated catalogues on save/read; missing entries pass, ambiguity/failure blocks, contradictions block save or mask covered days (including shadowed automatic links) until revoked.
- Console and workers share dated catalogues. Reconnects need fresh verification (including during manual overrides); automatic discovery rechecks when overrides end. Console lookups may spend a catalogue's next attempt early while respecting pauses, budgets and incidents; interactive refusals return form errors.
- Complete unit-days commit independently by unit EIC and day; identical answers add a receipt, conflicting revisions enter quarantine and empty replies stay unpublished.
- Plants check membership/capacity independently. First-version KGÜP totals need one response or a proven common revision across units/pages; unproven complete days save a withheld receipt with edition links and allow rechecks without totals. Sibling failures keep committed unit editions without a partial receipt; retries reuse them. Newer editions trigger another attempt; legacy snapshots stay private.
- `retrieved_at` records provider observation time; `ScheduleKnowledge.available_at` gates private visibility and screen times, and `src/pyracast/metering/official_schedule_knowledge.py` orders per-plant decisions by `sequence`. Dispatch publishes missed availability stamps. Rechecks need a fresh observation for that request.

## Checks
- Platform admins run read-only checks (one logical call per console permit), yielding to due work with counts and fixed outcomes.
- `check_market_responses` compares realtime day, plan day and settlement month against current period/link records (latest before `--stored-before DAY`); withheld receipts block older totals. `check_settlement_corrections` bounds settlement changes across reads, rereads three months past nightly collection and skips months without stored hours (incomplete).
