# Collect EPIAS reported production and settlement injection

The dispatcher's `metering` phase schedules eligible daily `realtime_generation` and monthly
`settlement_injection` jobs for each enabled connection. It uses [shared market account admission](dispatcher-cycle.md)
to publish due work. A worker leases a job, fetches meter data, stores a hashed `EpiasSnapshot`
per admitted day and attempt, and records the outcome and a calibration preparation request.
Held meter readings appear in Production and Comparison. Collection and recovery status appear
in the platform console.

One PostgreSQL account row governs measured data, directories, plans and manual plan checks. It stores the outstanding dispatch reservation, running permit, shared pause and the endpoint and outcome of a refusal. An HTTP 429 returns the attempt and pauses the entire account for at least one dispatcher cycle (30 seconds). A longer Retry-After sets the pause. Delays below 30 seconds use the floor. An absent or malformed header, including a negative delay, gives a 15-minute pause. A 503 with Retry-After also pauses the account. Missing or rejected credentials during a job return its attempt and pause the account for 15 minutes. An operator can retry a console credential failure immediately. A successful request after recovery clears the current refusal. Workers check the permit and the last permitted request start before sign-in, directory reads and each page. Rights to publish a result are checked again in the write transaction.

## Entry points

- The dispatcher runs `metering.scheduler.enqueue_due_epias_jobs` for active plants. The scheduler
  determines each feed's range and due settlement checks from stored state.
- `collect_epias` on queue `epias` calls `metering.jobs.run_epias_job`. The job pins its provider
  identity, period and configuration.
- `refresh_settlement_directory` on queue `epias` claims the earliest due feed and admits a
  bounded group of due feeds for one settlement directory download.
- Connection and configuration writers call `enqueue_connection(..., initial=True)` in their
  transaction. See [connection](epias-connection.md) and [configuration](plant-configuration-revision.md).
- `EpiasClient` uses CAS at `giris.epias.com.tr/cas/v1/tickets` and the electricity transparency
  endpoints `realtime-generation`, `injection-quantity` and `injection-quantity-powerplant-list`.

## Sequence

```mermaid
sequenceDiagram
    participant D as dispatcher
    participant DB as PostgreSQL
    participant E as EPIAS
    participant Q as RabbitMQ
    participant W as worker
    D->>DB: Lock each active feed and schedule eligible initial, nightly and repair slots
    D->>DB: Determine due work and reserve the shared account
    D->>Q: Send the reserved job or settlement check ID
    Q->>W: Deliver the ID
    W->>DB: Recheck admission and claim the lease
    alt Meter collection
        W->>E: Fetch the pinned day or month
        W->>DB: Recheck the lease, identity and configuration
        W->>DB: Clip readings to production start and store daily snapshots
    else Settlement directory
        W->>E: Download the settlement directory once
        loop each admitted current feed
            W->>DB: Recheck eligibility and store the match or candidates
            W->>DB: Enqueue missing eligible months for a unique verified ID
        end
    end
```

## Data

| Table | R/W | What |
|---|---|---|
| `metering_epiasconnection` | R/W | Enabled, revision, `provider_plant_id`, EIC; settlement worker writes `settlement_plant_id`, `settlement_checked_at` and ambiguous candidates; row lock |
| `metering_epiascollectionjob` | R/W | Slot, lease, attempt count, scheduled availability, retry deadline, status and bounded refusal evidence. The dispatcher calls `expire_meter_jobs` to end expired slots. |
| `metering_marketaccount` | R/W | Shared reservation, permit, provider pause and last refusal |
| `metering_epiassnapshot` | R/W | One per job, attempt and target day: filtered raw rows, normalized readings, `content_sha256`, `complete`, `available_at` |
| `regions_region` | R | Row lock, timezone, trash state and current approval |
| `plants_plant`, `plants_plantconfiguration` | R, W | Row lock, `current_configuration`, `configuration_is_current`; `calibration_preparation_due_at` is set by `request_preparation` |
| `plants_calibrationrun`, `plants_calibrationactivation`, `plants_plantevent` | R/W, R, W | Written by the preparation that follows the commit (or the dispatcher's calibration phase), outside the job transaction: it skips while a run is `pending` or `running`, compares earlier runs of the latest activation, then may insert a pending run and a `calibration_scheduled` event |
| `forecasts_dispatcherstatus` | W | `record_dispatch_phase("metering", ...)` after every cycle |

## Authorization

- No user principal. Tenant scope follows job -> connection -> plant -> region; every write is keyed by that job or connection. Each job pins the verified connection's identity in `provider_plant`.
- The scheduler only takes connections with `enabled=True` on plants whose region is not trashed, and `enqueue_connection` requires a current configuration (`plants/operations.py` `configuration_is_current`).
- `jobs._current` checks under the row locks at claim, after failure and at publication that the connection is enabled, its revision matches, the plant ID and EIC match (settlement ID for settlement jobs), and the configuration is current.
- Lease ownership (`_owns`: running, same token, unexpired) is rechecked under lock before any failure or publication write.
- One platform credential pair is shared by all tenants. It is sent only in the login form to the fixed CAS host; the ticket goes only in the `TGT` header to the fixed data host. `EpiasClient` follows no redirects and rejects responses echoing the username, password or ticket (`unsafe_epias_response`).
- Database: `epiascollectionjob_slot_uniq`, `epiassnapshot_job_attempt_target_date_uniq`, status, source and `epiascollectionjob_lease_chk` constraints, deferred composite FKs pinning snapshot -> job -> connection, configuration and plant (declared in `src/pyracast/schema_objects.py`), and the `epiassnapshot_immutable` trigger that refuses every update of a stored snapshot.

## Failure paths

| Condition | Result |
|---|---|
| One connection raises while scheduling | Logged as `metering_connection_failed item=connection:<id>`, the connection is skipped for 15 minutes in that process, the others are scheduled and already-due work remains eligible for publication; `DispatcherStatus.last_error` = `items_failed:<n>`, admin "dispatcher phases" check; a one-shot `dispatch` exits with `CommandError` |
| A market scheduling step raises | Later steps run, the dispatcher attempts publication, and the phase records its failure count |
| `actor.send` raises (RabbitMQ unavailable) | The phase records the failure. An unpublished reservation becomes eligible again when it expires. |
| Queue holds 1,000 or more messages | Publication is skipped with a `publication_skipped` warning; ids stay in the database |
| Settlement lookup fails with `EpiasError` | `settlement_plant_id` stays null, the failure is logged (`epias_settlement_lookup_failed`) and the check is retried after 1 hour; a missing or ambiguous match is checked again after one day inside the nightly window. An ambiguous match retains the candidates for platform verification |
| Job or a parent row missing, job not due, leased or terminal | `claim_epias_job` returns None, nothing written |
| Lock timeout or deadlock in `claim_epias_job` | The delivery ends normally with `job_claim_contended` (`worker-runtime`); the job is left as it was for a later metering phase |
| Connection disabled or changed, configuration replaced, or plant outside current approval | `superseded`, terminal |
| Retry deadline reached before claim or request, or found expired by the dispatcher | `failed`, `retry_window_expired` (a credential error stays the job's error) |
| Job claimed again after three attempts, for example after its third lease expired (yesterday's nightly job is exempt) | `failed`, `attempts_exhausted` |
| Credentials missing or rejected (`epias_credentials_missing`, `epias_credentials_rejected`) | The attempt is returned and the job waits 15 minutes; the error stays the job's `last_error` and its outcome when the window ends; a rejected sign-in stops further sign-ins of the process until it restarts |
| HTTP 429 | The attempt is returned and the shared account observes the pause described above. The job records `epias_provider_failure` and ends if its deadline falls in the pause. |
| HTTP 408, 425, 5xx except 501/505, 401 from a data endpoint, transport, schema, interval, unsafe-response or request deadline error | `pending` with backoff, or `failed` when the budget or window ends. Windowed retries wait at least 30 minutes. A 503 with `Retry-After` also pauses the shared account. |
| Any other unexpected HTTP status (for example 400, 403, 404, a redirect) or an answer above 32 MiB | `failed`, `epias_provider_failure` |
| Response plant, day, source kind or period differs from the job | `epias_response_identity_mismatch` raised, recorded as `epias_provider_failure`, retried like a provider failure |
| Lease lost before a failure or publication write | The worker discards the response. The dispatcher can reserve the expired job again while it is eligible. Admin health records `interrupted_metering`. |
| Realtime day missing an admitted interval or total | Snapshot kept, `partial_data`; yesterday's nightly job retries every 30 min to 09:00, older windowed days every 30 min, backfill days after 30 then 60 min; `failed` after three attempts |
| Settlement period empty or incomplete | Snapshots kept, job ends `awaiting_publication` with `unpublished_data` or `partial_data`; only a later nightly job refetches, and only for the last 2 (Monday 3) months |
| The preparation after the commit raises | Snapshots and the job outcome stand; the failure is logged and the plant is prepared again an hour later |
| An exception while fetching, validating or publishing a claimed attempt | `metering_job_failed job=<id> attempt=<n> error_type=<class> origin=<module>:<line>:<function>` is logged at ERROR, never the exception message |

## Rules and invariants

Before scheduling, the metering phase supersedes up to 100 unclaimed or expired background jobs
whose configuration, location revision or connection identity has been replaced. A worker with
a live lease checks its own identity when it returns. A temporarily trashed or suspended region
can resume a still-current job after restoration or reapproval.

- Measured work follows the shared account, region, plant, connection and job lock order. Both directory and data requests run outside the database transaction. `request_preparation` only updates the already locked plant row; the preparation after commit takes Tenant, Region and Plant in its own transaction. The dispatcher expires open slots with a bulk update.
- Nightly window: region-local 00:00 (first existing half hour) to 09:00 (`collection_window.nightly_window`); no daily jobs if the connection changed inside tonight's window. Deadline-bearing and other nightly jobs remain eligible during the morning update. Target days are counted in Europe/Istanbul.
- Daily run: the eligible days among yesterday and the six older days, and the eligible months among the last two completed months (three on Monday) once a settlement ID is known. Each nightly job gets the 09:00 retry deadline. Only yesterday's realtime job retries without an attempt cap; claiming a windowed job pushes `available_at` 30 min forward.
- Meter period: the unbroken run of a connection's revisions that measure the same meter, recorded on each revision as `meter_period_start`. A reconnect continues the period when the previous revision is the one just before it, the plant EIC and realtime ID are the same, the settlement ID is unchanged or newly learnt, and no other connection recorded the EIC in between. A new realtime ID, a replaced settlement ID or a handover starts a new period. The database keeps revisions of one EIC in append order and refuses a stored start that breaks these rules. Each activation keeps its own job keys and fence; collection, repair and the initial batch read every activation of the period.
- Repair: inside the window, an eligible realtime day 8 to 90 days back or settlement month 4 to 12 months back that has no snapshot in the current meter period and configuration and no open job gets a job of the current revision, newest first, at most 31 jobs per connection and night in that range, and at most 3 nights per slot whose repair failed after a request; it has the window's `retry_until` and three attempts.
- For market day D, the collection floor is the later of the production start and D minus 366 days.
  Realtime covers completed days from the later of that floor and D minus 90 days. Settlement covers
  the last 12 completed months whose last day is on or after the floor. Empty ranges create no
  reading jobs. For an enabled feed missing its settlement ID, the nightly directory check starts
  in the first production month. An empty result schedules the next check one day later. Realtime
  collection continues while the settlement ID is missing.
- Initial backfill uses `scheduled_for = max(connection.updated_at, configuration.created_at)`.
  It holds the initial range minus the days and months a succeeded job of the meter period
  collected for the configuration and the slots the current activation already holds; a job
  counts for a slot only under the connection's current realtime or settlement ID and EIC, and
  for a month only when it runs to the month's last day, so a
  same-meter reconnect queues only what the meter missed while a new meter or configuration gets
  the whole range. Uncollected slots are recovered within the current range under the connection
  lock. Later
  nightly cycles can begin collection when a newly operating plant reaches its first completed
  day or month. Only the previous-day job inherits a deadline when backfill starts inside the
  window. A changed production start creates a new configuration and its own eligible backfill.
- The directory worker rechecks each feed's revision, EIC, configuration, eligibility and missing
  settlement ID under lock. A unique match can fill a null ID without advancing the connection
  revision, and queues the missing eligible months. Directory candidates and known IDs occupy
  the settlement namespace.
- Initial rows without a nightly deadline enter shared background admission. Replaying an initial batch preserves its classification. The previous-day realtime row moves to nightly admission when it gains its nightly deadline.
- `succeeded`, `failed`, `superseded` and `awaiting_publication` are terminal. Slots are looked up by key whatever their status, so a terminal slot is never retried; new work needs a new `scheduled_for`, connection revision or configuration.
- The worker checks `retry_until` at claim and before each request. The retry rule respects the same deadline. A response requested before 09:00 can still be stored after it.
- Settlement requests cover one calendar month (at most 31 days) with page size 100; realtime requests cover one day. A sign-in or page request starts only within 100 s of the job's start, and each answer is read within 30 s. The CAS ticket is reused for 7,140 s per process and dropped on any 401 or 403.
- A retry writes a new immutable snapshot per admitted market day. Publication uses midnight in the job configuration's plant-local timezone to exclude pre-start raw and normalized readings. Completeness and digest apply to admitted data. Missing eligible hours remain missing under `hour-start-istanbul-v1`.
- Leases last 5 minutes; every step adds monotonic elapsed time to `now`. Dramatiq never retries; the dispatcher reserves a single market job and the worker acquires the account permit when it claims the business row. A duplicate cannot start a second request.
- EPIAS scheduling requires an active plant with a current approved configuration. An approved site-free configuration is eligible.
- `delivery_health` counts `overdue_metering`, `interrupted_metering` and `failed_metering` (failed jobs scheduled in the last day); `awaiting_publication` is not counted.

## Tests

- `tests/test_production_range.py`: initial and nightly ranges, settlement discovery and fences, repair limits, admitted publication and configuration isolation.
- `tests/test_claim_contention.py`: a delivery behind a held region lock ends without claiming.
- `tests/test_meter_period_continuity.py`: the stored meter period and its database guard, collection, outage scope, settlement evidence and weather days across a same-meter reconnect; `tests/test_meter_period_migration.py`: the backfill of stored periods.
- `tests/test_metering.py`: scope, duplicate workers, lease expiry, failure redaction, identity mismatch, supersession, partial data, purge during claim or scheduling. `tests/test_metering_nightly.py`: window, deadlines, 30-minute retries and collection while forecasts are paused. `tests/test_metering_repair.py`: repair horizon, nightly cap, three repair nights.
- `tests/test_metering_settlement.py`, `tests/test_metering_history_backfill.py`: monthly split, unpublished settlement, EIC lookup outside locks, 90-day and 12-month backfill idempotency, backfill after a configuration revision, publication standing while preparation raises.
- `tests/test_epias.py`, `tests/test_epias_settlement.py`, `tests/test_epias_credentials.py`, `tests/test_epias_deadline.py`, `tests/test_collection_window.py`: client parsing, pagination, TGT reuse, redaction, credential outcomes, request and body deadlines, window edges. `tests/test_metering_runtime.py`: credentials cache, duplicate dispatch through the stub broker, opt-in RabbitMQ delivery (`PYRACAST_LIVE_QUEUE=1`). `tests/test_epias_live.py`: captured-fixture replay and opt-in live check (`PYRACAST_EPIAS_LIVE=1`).
- Phase level: `tests/test_dispatch_isolation.py` (a failing connection does not stop the others or publication, one directory read per admitted settlement group, short retry after a failed lookup), `tests/test_dispatch_resilience.py` (with `dispatch_epias` mocked). Health counters: `tests/test_delivery_health.py`, `tests/test_admin_health_queries.py`, `tests/test_admin_health_views.py`.
- Gaps: no test pins what `dispatch_epias` does when `actor.send` raises; the America/New_York test (`test_metering.py` `test_daily_slot_uses_region_night_independently_of_forecast_times`) pins window, `scheduled_for` and target days only at a moment where region and Istanbul dates agree, so none separates Istanbul from region-local target days; none for a lease expiring during a multi-page fetch, or recovery after a binding was briefly not current. No Playwright coverage (no UI); `web/tests/epias-production.spec.ts` covers the production screen with mocked APIs.

## First KGÜP source and coverage

An approved plant in `Europe/Istanbul` with an enabled EPİAŞ production connection enters automatic verification. Pyracast uses the connection's exact plant EIC to find the plant in the dated market catalog, obtains its complete set of settlement units (UEVÇBs) and verifies a single organization for every unit ID and EIC. The existing connection is sufficient when the catalogs agree. Each archived delivery date is checked against that date's market units and organization memberships. Overlapping mappings within one workspace cannot assign the same unit to different plants. A plan link's identity is the plant, its plant EIC and the set of its unit EICs; market unit, catalog plant and organization numbers are not part of it. A new meter revision checks the plan link again. When the identity is unchanged and the plant EIC stayed on this plant throughout, with no other EIC on this connection and no other plant's connection to the EIC in between, the existing link continues with its dates and confirmed bases and records the new revision as its verifier. Otherwise the link ends on that day and a new link starts without a confirmed basis. The first revision that created a link stays its key for review holds, so a hold survives a reconnect. Only a worker holding the market account's permit can check a link again or publish a plan, and a publication or outcome is refused once the worker's permit has lapsed, so a collector held across a reconnect writes nothing after the link was checked again. Each start, renewed check, end, removal and basis confirmation records one plant event. Daily collection compares the same identity before it reads the market directory. [EPİAŞ UEVÇB listing](https://seffaflik.epias.com.tr/electricity-service/technical/tr/index.html#_uevcb-list) and [first KGÜP service](https://seffaflik.epias.com.tr/electricity-service/technical/tr/index.html#_dpp-first-version).

Collection starts with up to 365 recent delivery dates for an automatic mapping. The first dispatcher cycle from midnight Türkiye time creates that day's plan job if it is missing. Whether the dispatcher or a backfill creates the job, its earliest request time is 00:05 on the delivery date or the time it is queued, whichever is later. Reservation and claim enforce the 00:05 start for existing jobs too. From 00:05, plans for several plants are requested one after another under the market account's single reservation. Each lookup and plan request uses the delivery date. The daily window closes at 09:00 the next day. Newly queued older days have no daily deadline. When the daily window closes, ordinary daily jobs join the historical queue for the same plant, mapping and date with three new attempts. A superseded job for an unarchived date can resume when its plant and mapping regain eligibility within the collection window. The dispatcher selects one due unit across the shared market account per cycle. Daily plan deadlines take priority over discovery and historical plans.

An HTTP 400 from the plan request within the daily window keeps the job pending on the same cadence as an unpublished plan. Collection waits at least 30 minutes between ordinary retries, respects provider pauses and can schedule a final attempt one minute before the window closes. The job records the plan response, spends one attempt and retains its automatic return count. The shared account remains available for other work, including the nightly reading.

A refusal other than an in-window HTTP 400 from the plan request, an exhausted attempt budget, or a final unpublished or incomplete reply can schedule up to three automatic returns on the same job. Each allows one chargeable attempt after a pause of at least one, six, or 24 hours from the preceding ending. A returning daily job keeps its priority until its window closes and carries its remaining attempt into the historical queue. The missing day must lie within the plan page's 366-day history at the scheduled return time, with a mapping free of review holds. For an unpublished or incomplete reply, the scheduled return and its claim must both fall before 09:00 Türkiye time on the third day after delivery. The worker checks the provider gate, mapping, archive and time limits again before issuing a request. A lost lease spends the attempt. A rate limit or credential pause returns it and preserves an existing publication deadline.

A job ends awaiting publication for an unpublished or incomplete plan, and failed for refusals or exhausted attempts, when no automatic return is available. **Try N days again** requeues eligible final days and retains their spent return count. Jobs that already used returns get the three ordinary capped attempts after a manual retry. Automatic verification that exhausts its attempts stays failed and needs operator review.

The worker log records the failed call and its HTTP status or transport class even when the worker loses its lease. An attempt that finishes under its lease replaces the job's previous call and status. Success or an outcome without a failed request clears both fields.

Market-account work, including plan discovery, collection and measured production, shares the account pause, including its dispatcher-cycle minimum after a 429. The shared wait still applies if a mapping or connection changes during the request or the day has already been archived when the worker finishes. A 429 also delays the individual job by at least 30 minutes for collection or one hour for discovery, without using an attempt. The collection delay carries over into the historical queue when the daily window closes. Forecasts from another provider can proceed independently.

When a region is suspended during rate-limited discovery, reapproval allows the same meter revision's job to resume with its delay and remaining attempts. Moving the region to the bin retires that revision. Restoring a blank-declaration feed leaves it held until a platform administrator requests Reconnect and verification succeeds. The new revision has its own discovery job. Verification and discovery both respect the account's existing pause.

Each saved hour sums the verified units' solar plan in MWh. Every unit must cover the complete local day, report a solar quantity equal to its total and contain no other nonzero fuel quantity. Explicit zero is valid. An empty reply, a partial reply and a transport failure leave the existing archive intact and have distinct statuses. Each snapshot records its unit identities, retrieval times and normalized hours. Verified changes append a revision. EPİAŞ added the first version view in December 2024. Historical coverage depends on the records returned for each unit and date. [KGÜP response schema](https://seffaflik.epias.com.tr/electricity-service/technical/tr/index.html#_kgupdatadto) and [EPİAŞ 2024 activity report](https://www.epias.com.tr/wp-content/uploads/2025/04/4-2024-Yili-Yonetim-Kurulu-Faaliyet-Raporu.pdf#page=31).

Platform administrators open **Plant schedule (KGÜP)** from plant setup, past-day estimates, or the console overview when a plan step is waiting for them. **Action needed** appears first when a mapping needs review, automatic verification stopped, the EPİAŞ connection is missing, stored plans need a measurement basis, or plans were not received. A mapping change calls for review when the preferred mapping for a day from the start of the history window through today is on hold and has no stored plan for that day, and while today's preferred automatic mapping is on hold, also after a reconnect checked it again. **Review mapping** opens the market catalog. **Try N days again** requeues eligible missed days through today and skips dates on hold. **Past plans** shows a count for days in the history window covered by the mappings the collector can use, starting with the first covered day. A day waiting for an automatic return counts as collection in progress. A progress bar appears while days are waiting and collection can continue. When collection settles or is blocked, the count appears alone. The page skips the coverage section when collection is blocked and no dated coverage is available.

A platform administrator can confirm what stored plans measure from the mapping's first day. The scope ends before the next confirmed period or the mapping's end. If a different basis already starts on the first day, the earlier confirmation stands. If the mapping is no longer active, the form returns to the schedule page and reports the change. **Advanced options** offers dated confirmation with a required date and explains that it applies until the next confirmed period. Both forms report how many stored plan days their confirmation covers. The advanced list shows the effective periods up to the mapping's end and retains all confirmation records. The [comparison](forecast-performance.md) uses the applicable basis for scoring.

**Advanced options** shows the delivery date and save time of the latest saved plan when an archive exists. It also opens the market catalog, dated mappings and archive rechecks. An archive recheck verifies the saved day's identity even when its mapping is on hold or the day was first saved on a return. If its lease attempts run out, it ends with `attempts_exhausted`. If automatic matching needs review, the history view links directly to the catalog. Search by organization and effective date, choose the intended unit and confirm the dates. The selected identifiers carry forward and saving rechecks them. A manual mapping takes precedence for collection and comparison on its effective dates, and its plans are compared only while the plant's production carries the plant code it was saved for. Automatic collection and archives remain available on dates outside that period. While a manual mapping covers today, a reconnect's check of the automatic link waits until the manual mapping no longer covers today: stored automatic days keep their comparison, and a missing day outside the manual period stays without a plan until then. Removing the manual override restores the applicable automatic mapping. A superseded return stays off the queue while that mapping is on hold. Revoking an automatic mapping removes every automatic link of the plant with the same identity for all dates, records the acting administrator and stops their collection and comparison. A later discovery of that identity, even after a reconnect, ends as removed and the plan step asks for review. A same-day closure by discovery is not a removal. Revoking a manual mapping affects that mapping only. Revocation retains the removed mapping's archive until region purge.

Choose a date range under **Past plans** in **Advanced options** and use **Fetch missing days**. Each request covers up to 366 days through today and requires a verified mapping for every selected day. Collection runs in the background. Refresh progress to see archive counts, active jobs, publication gaps and failures for the selected dates.

Keyboard focus follows catalog results, the selected unit’s confirmation form and requested progress. Validation errors move focus to the error summary.

**Collect history for these dates** queues missing or failed days within a fully mapped range of up to 366 days. **Verify a saved day again** checks an archived day, at most once per hour. Identical results reuse its snapshot. A verified correction preserves the previous version.
