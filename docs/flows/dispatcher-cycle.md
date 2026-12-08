# Dispatcher scheduling and publishing cycle

A long-running `pyracast dispatch --loop` runs method, notifications, collection, calibration, retention, metering, plant preparation, background work and outage detection in that order. The publishing phases read PostgreSQL for due work and send job ids to RabbitMQ. Preparation reconciles weather scopes. Background work reserves at most one weather load, initial production job or past-day calculation per cycle. Each phase records its attempt, success, failure code, duration and published count in `DispatcherStatus` and logs `dispatch_phase_finished`. The health check and operations screens read the phase status.

The market phase reconciles declarations and creates jobs in PostgreSQL before it publishes. A failed plant does not stop publication of work that is already due. The account gives first priority to daily plans and the previous day's production by deadline, with plans first on ties. Other nightly production, plan discovery, directory checks, historical plans and initial meter history follow. Historical meter and directory work waits when it would overlap a morning update or a due forecast slot. Workers check the account token, business eligibility and request deadline before sending. A provider-directed pause or credential backoff applies to every participant, including console plan verification.

The default dispatcher publishes at most one market job per 30-second poll, or at most 120 jobs per hour before accounting for cycle time, lease contention and pauses. Each job can make multiple provider requests under its permit. When a job finishes, the next queued job can be sent on the next polling cycle.

## Entry points

- Command: `pyracast dispatch [--loop] [--poll-seconds N] [--stop-file PATH] [--heartbeat-file PATH]` (`src/pyracast/orchestration/management/commands/dispatch.py` `Command.handle`; the `pyracast` script is `pyracast.cli.main`, a Django management entry). The default interval is `background.deadlines.DISPATCH_POLL_SECONDS` (30 s). Without `--loop` it runs one cycle and raises `CommandError` if any phase failed.
- Cycle: `pyracast.orchestration.dispatcher.run` captures a cutoff and builds `dispatcher.phases` from the job kinds of `orchestration.kinds` on every cycle.
- Production actor: `deploy/compose.yaml` service `dispatcher` runs `pyracast dispatch --loop --poll-seconds 30 --heartbeat-file /tmp/dispatcher-heartbeat` (`restart: on-failure:5`, `stop_grace_period: 660s`, waits for healthy `postgres` and `rabbitmq`). Its healthcheck turns unhealthy when the heartbeat file is older than 300 s (60 s interval, 3 retries). `deploy/install-release.sh` stops it first, before the workers, api and web; `deploy/smoke.sh` runs one-shot `pyracast dispatch` in the api container while the dispatcher service is also running.
- Development actor: `scripts/dev.py` role `dispatcher` runs `django dispatch --loop` and appends `--stop-file .dev/dispatcher.stop`.
- Phase operations are `dispatch_method_issues`, `dispatch_notifications`, `dispatcher._collection` (collection and provider revalidation), `dispatch_calibrations`, `dispatcher._retention` (purge, purge warnings and the retention sweeps), `dispatcher.dispatch_epias` (shared market work), `reconcile`, `dispatch_background` and `dispatcher._outages` (detection and paired evaluation).
- Status write: `orchestration.dispatcher.record_dispatch_phase`. Readers (other flows): `orchestration.delivery_health` via `check_delivery_health` (run by `deploy/watchdog.py`) and via the admin Overview and Operations screens (`pyracast.platform_admin.read_models`), read-only `DispatcherStatusAdmin`.
- Screen: none. No HTTP endpoint triggers or controls the dispatcher.

## Sequence

```mermaid
flowchart TD
    Start["handle: validate --poll-seconds"] -->|"not finite or not positive"| Err["CommandError"]
    Start --> Sig["shutdown_control: SIGINT, SIGTERM, stop file"]
    Sig -->|"already requested"| Exit["return"]
    Sig --> Broker["make_broker (lazy, no connection yet) and register_actors"]
    Broker --> Loop{"shutdown requested?"}
    Loop -->|yes| Close["finally: broker.close"]
    Loop -->|no| HB["heartbeat file touched when a queue-depth read answers"]
    HB --> Cutoff["run: capture the cycle cutoff and build the phases"]
    Cutoff --> S["method: schedule enrolled plants and publish due morning checks at the cutoff"]
    S --> N["notifications: schedule and publish ready reminders at the cutoff, then publish outbound mail"]
    N --> C["collection: use cycle cutoff, publish ready jobs and provider revalidations"]
    C --> K["calibration: due checks and requested preparations, publish pending run ids"]
    K --> R["retention: purge_expired, warn_before_purge, then each sweep of retention.RETENTION"]
    R --> M["metering: reconcile declarations, schedule work, reserve and publish one account job"]
    M --> P["reconcile: cancel invalid loads and consider one new weather scope"]
    P --> T["background: reserve and publish one eligible unit when quiet"]
    T --> O["outage detection and paired evaluation"]
    O --> Done{"--loop?"}
    Done -->|"no, failures"| Fail["CommandError: Failed dispatch phase(s)"]
    Done -->|"no, clean"| Close
    Fail --> Close
    Done -->|yes| Wait["wait poll seconds, publishing due mail every 2 s"]
    Wait -->|timeout| Loop
    Wait -->|"stop requested"| Close
    subgraph Each["around every phase"]
        P1["close_old_connections"] --> P2["run operation"]
        P2 -->|exception| P3["log dispatch_phase_failed, error = class name"]
        P2 -->|"items failed"| P7["error = items_failed:n, published kept"]
        P2 -->|ok| P4["error = empty"]
        P3 --> P5["close_old_connections, record_dispatch_phase"]
        P7 --> P5
        P4 --> P5
        P5 -->|exception| P6["log dispatch_monitoring_failed, failure monitoring"]
    end
    N -.-> Each
    Q[("RabbitMQ queues: notifications, default, method, retrospective, calibration, epias, outages")]
    N -.->|"send_forecast_reminder, send_outbound_mail"| Q
    C -.->|"collect_forecast, revalidate_provider_account"| Q
    S -.->|issue_method_forecast| Q
    K -.->|calibrate_plant| Q
    M -.->|"collect_epias, collect_first_kgup, discover_first_kgup, look_up_eic, refresh_settlement_directory"| Q
    T -.->|"load_weather_history, collect_epias, compute_retrospective_unit"| Q
    O -.->|"detect_outages, evaluate_outage_shadow"| Q
    M -.->|"reserve one due unit"| A["MarketAccount in PostgreSQL"]
```

## Data

| Table | R/W | What |
| --- | --- | --- |
| `forecasts_dispatcherstatus` | W | One row per phase, upserted after the phase: `attempted_at`, `succeeded_at` only on success, `last_error` = failure code or empty, `duration_ms`, `published` (ids sent; null for retention or a raising phase) |
| `notifications_reminderschedule`, `connections_sitebinding`, `accounts_membership`, `account_emailaddress` | R | Enabled schedules, binding eligibility and effective recipients |
| `accounts_tenant`, `notifications_notificationsettings`, `regions_region` | lock | Per slot: tenant, recipient-limit row (pk 1, created if missing), region |
| `notifications_notificationdelivery`, `notifications_deliveryrecipient` | R/W | One delivery per schedule slot created with its frozen recipients (`skipped` with the refusal code when recipients are invalid, missing or over the limit, or `missed_schedule` when over 2 h late); ready ids selected |
| `notifications_outboundmail` | R/W | Expired mail ended as `skipped`/`expired`; due mail selected and stamped `published_at` (again only after a minute); retention deletes ended mail 7 days after `finished_at`, and the mail of the closed invitations it deletes |
| `regions_region`, `connections_sitebinding`, `connections_provideraccount` | R / lock | Morning collection eligibility. Scheduling locks each region row. |
| `connections_provideraccount` | R/W | Collection: accounts whose `revalidation_due_at` has passed are locked `FOR UPDATE SKIP LOCKED` and leased (`revalidation_due_at = now + LEASE`); an unpublished lease is due again at once |
| `forecasts_collectionjob` | R/W | Forecast and estimated-actuals jobs created or re-armed (`stale` to `pending`), older waiting forecasts marked `stale`/`forecast_superseded`; ready ids selected |
| `plants_plantmethodfacts`, `method_forecasts_methodslotjob` | R / W | Enrollment and due morning checks. The [method phase](method-issues.md) opens the day's job until the reference's local midnight for plants that lack it and marks superseded jobs stale. |
| `method_forecasts_retrospectiverequest`, `method_forecasts_retrospectiveunit` | R / R/W | Selects due units of open requests and commits `dispatched_at` before sending a unit id. The [past-day flow](retrospective-values.md#running-in-the-background) defines live priority and reservation expiry. |
| `incidents_outagedetectionscan`, `method_forecasts_outageshadowsample` | R/W | The outage phase selects due scans and evaluation samples, reserves each before publishing, and gives the live forecast window priority. |
| `plants_plant`, `plants_calibrationrun`, `plants_plantevent` | R/W | `next_calibration_check_at` and `calibration_preparation_due_at` advanced or cleared; run and `calibration_scheduled` event created, or `calibration_automatic_skipped` event; pending or lease-expired run ids selected. Inputs read: see `calibration-automation` |
| `accounts_tenant`, `regions_region`, `plants_plant`, `plants_calibrationrun` | lock | Calibration locks the tenant, region, plant and then the run |
| `metering_epiasconnection`, `metering_epiascollectionjob` | R/W | Enabled connections and new initial, nightly and repair slots. Expired open jobs become `failed`. |
| `metering_eiclookup`, `metering_eicverification` | R/W | Current declaration reconciliation and due directory work |
| `metering_marketaccount` | R/W | Reservation for the highest-priority eligible work, running permit, provider pause and bounded diagnostic evidence |
| `regions_region`, `plants_plant`, `plants_plantconfiguration` | R / lock | Metering eligibility and night window; region and plant rows locked per connection |
| Trashed regions and their plants, `django_session` and `usersessions_usersession`, abandoned sign-ups, `accounts_workspaceinvitation` | W | Hard delete by the retention phase: the trash purge (see `trash-retention-purge`), sessions at expiry and device rows without a session, active sign-ups that never signed in with their own empty workspaces 7 days after `date_joined`, invitations 90 days after they closed; `regions_region.purge_warning_sent_at` stamped with warning mail enqueued for the workspace administrators |
| `notifications_notificationdelivery` | W | Retention clears `prepared_message` of ended deliveries 90 days after `scheduled_for`; the row, its typed metadata and its recipients stay |

## Authorization

- No user or HTTP boundary: the process runs with the application database role (`pyracast_app` in production) and touches all tenants. It trusts only database state.
- Collection checks for a current validated binding under the region lock. The method worker rechecks current approval, enrollment and the update clock under its claim locks. Reminders check `revision_can_notify` and recipient limits, calibration checks `_authorized`, and metering checks `configuration_is_current` and `enabled`.
- A plant has no trash of its own; its region (location) is the boundary. The schedulers and market reservation exclude trashed plants. Each worker rechecks current eligibility before a request or write.
- Viewing `DispatcherStatus` requires the platform admin site (active staff superuser with MFA evidence: `DispatcherStatusAdmin`, Overview, Operations); the admin is read-only and no write path exists outside the command.

## Failure paths

| Condition | Result |
| --- | --- |
| `--poll-seconds` not finite or <= 0 | `CommandError` "--poll-seconds must be positive and finite", exit non-zero, no broker created |
| Stop requested before start | Returns immediately; nothing scheduled or published |
| SIGINT, SIGTERM or stop file during a cycle | Flag only; the cycle finishes its remaining phases, then the loop ends, the broker is closed and the process exits 0 |
| Any phase raises | Log `dispatch_phase_failed phase=<name> error_type=<class> origin=<module>:<line>:<function>`; `last_error=<class>`, `succeeded_at` kept; later phases still run |
| Items of a phase fail (a region, reminder schedule, calibration plant, connection, purged region, reclaimed sign-up) | The failure is logged as `<event> item=<kind>:<id> error_type origin` and the item backed off (process-local 15 minutes for schedules, connections and regions, a stored later check for calibration plants, none for collection regions); other items and pending-id publication continue; the phase records `items_failed:<n>` with its published count, collection `collection_regions_failed:<n>` |
| A shadow forecast plant fails to schedule | The dispatcher defers that plant for 15 minutes, publishes ready jobs and records `method_plants_failed:<n>`. |
| Background publication raises | Its own `background` status records the exception class. The `method` status keeps its result. |
| Outage scan or evaluation publishing fails | The phase still attempts the other publication step and records the first error and the completed step's published count. |
| Background admission lock busy, a job in flight, live work open or the 05:30–06:10 UTC quiet window in effect | The background phase succeeds with `published=0`. |
| A retention step or the reminder step raises something other than item failures | The phase ends there (later retention steps, or the mail step, do not run); the failure code is the exception class. Item failures of a retention step never skip the later steps; their counts add up to `items_failed:<n>` |
| Pending-id read or send fails | Collection logs `collection_publish_failed` and keeps its scheduling error as the recorded error, else the exception class; a failed revalidation publication logs `revalidation_publish_failed` and records the collection error or its own class name, keeping the collection's published count. After a scheduling failure the other phases log `<phase>_publish_failed` and record the scheduling error with a null published count |
| Settlement worker cannot read the directory | The worker records `epias_settlement_lookup_failed` and a one-hour retry for the eligible group. Applicable provider pauses also govern the next attempt. |
| Settlement directory returns no unique match | The worker stamps the check for a later nightly cycle. Ambiguous entries remain available for platform review. |
| RabbitMQ unreachable | Startup still succeeds (connection opens on first send). The heartbeat is not touched, so the container is unhealthy within `BROKER_OUTAGE_RESTART` (8 minutes) and the watchdog restarts it. An unreadable queue depth publishes anyway (`queue_depth_unavailable`): the send reconnects or fails the phase, and a phase with nothing to send records success |
| Queue holds 1,000 or more messages | Publication to it is skipped (`publication_skipped queue=... depth=...`); ids stay in the database |
| Broker send fails mid-phase | Remaining ids of that phase stay unsent. A market or retrospective reservation expires after five minutes and can then be selected again. |
| PostgreSQL session lost | Phase records `OperationalError`, or `items_failed:<n>` when the loss hit a per-item step; `close_old_connections` reconnects before the status write and the next phase |
| Status write fails | Log `dispatch_monitoring_failed`; counted as failure `monitoring`; nothing persisted |
| One-shot run with any failure | All phases run, broker closed, then `CommandError` "Failed dispatch phase(s): ..." |
| Loop with persistent failures | Process never exits; only `DispatcherStatus` and logs show it; `check_delivery_health` fails |
| Phase row missing, `last_error` set, or no success within max lag (5 min default) | `delivery_health` lists it in `unhealthy_dispatch_phases` |

## Rules and invariants

- The method, notifications and collection phases schedule and select jobs at the same cycle cutoff. The method phase creates the rows that reminders may wait for and collection checks for unfinished morning windows. Reminders publish before collection. A slow cycle still delays the next cycle's reminders. Claims, leases, outbound mail and phase status use fresh timestamps. Outbound mail is also published every 2 s between cycles. A failure there is logged (`mail_publication_failed`) and the wait goes on.
- Publishing is not a state change: every cycle re-sends up to 100 oldest ready ids per queue, whether or not they are already queued, except the market account, which reserves one due job, mail, which is stamped `published_at` and re-sent after a minute, and provider revalidation, which sends every due account once with its lease. Past-day publication uses a database reservation and skips the broker depth check. Delivery is at-least-once; workers deduplicate through `claim` leases. A queue at 1,000 messages receives nothing until it drains. Publication records market and past-day reservations, mail stamps and revalidation leases. Scheduling expires old meter and mail jobs.
- Ready means due (`available_at`) and waiting (`pending` or `retry`), or running or sending with an expired lease; collection also includes throttled retries whose provider cooldown was cleared. EPIAS jobs have no `retry` status.
- The scheduler re-arms a stale forecast job of the latest slot unless its `last_error` is `quota_exhausted` (the binding's day bound) or `schedule_disabled`; those end the slot.
- Concurrent dispatchers coordinate through row locks (`select_for_update` on tenant, region, plant, connection) and unique keys `collectionjob_binding_endpoint_scheduled_for_uniq`, `notificationdelivery_schedule_scheduled_for_uniq`, `calibrationrun_plant_uniq` (one pending or running run per plant) and `epiascollectionjob_slot_uniq`. A short advisory lock serializes reservations and claims for the shared market account. One settlement worker reads the directory for a bounded group of due connections and applies only results for the same identity and configuration.
- Lock orders: notifications tenant, recipient-limit row, region; calibration tenant, region, plant, run; collection region, then the due provider accounts (skipping locked ones); meter scheduling region, plant, connection; market workers account, region, plant, connection, then job as applicable; trash purge region, plants, provider accounts; sign-up reclaim addresses, provider identities, account, then its workspaces; invitation sweep the mail of its invitations, then the invitations (an invitation whose mail a worker holds waits for a later cycle).
- Plan publication locks the account, region, plant, mapping and job. Discovery publication locks the account, tenant, region, plant and job. Workers check that the permit and job lease still apply after acquiring these locks. A console plan recheck locks the operator, region, plant, mapping and job.
- Past-day dispatch try-locks `PUBLISH_LOCK` for the transaction and returns zero on contention. After acquiring it, dispatch locks the head unit and samples the decision clock. The worker claim takes the same advisory lock before admission reads and plant locks. Finishing a unit skips the publication lock and row-locks the plant, unit and request.
- Shutdown is checked between cycles and while waiting (0.1 s polling). A started cycle completes every phase. Compose allows 660 s.
- Recorded `attempted_at` is the phase end time, not its start; error codes are class names, `items_failed:<n>` or `collection_regions_failed:<n>`, never messages (provider responses and broker URLs are not logged).
- Bounds per cycle: one shared market reservation, up to 100 ordinary ids per queue, 100 due calibration plants and 100 requested preparations, 100 regions purged within a 200-statement budget (a region over it resumes first next cycle), 100 purge warnings, and `retention.SWEEP_BATCH` (500) rows per retention sweep, oldest first, each logged as `retention_swept rows=<kind> count=<n>`. Collection, notification and metering scheduling scan every approved region, enabled reminder schedule and enabled connection with no batch limit.
- Database sessions use `lock_timeout=5s` and `statement_timeout=60s`. Settlement directory requests run in the worker outside database transactions, with 5 s connect, 20 s read and 30 s body limits.
- The health check's 5-minute lag must exceed a full cycle plus the poll interval; a slow cycle marks every phase stale.
- Collection postpones publication for provider slots in an unfinished morning forecast
  window. Provider slots outside that window and all slots during catch-up stay eligible.

## Tests

- `tests/test_dispatch_resilience.py`: phase failure does not suppress later phases and one-shot raises; monitoring failure; loop recovers after a failed cycle; duration and published count; the mail purge beside failing retention steps; region count and first cause of a collection failure; mail published between cycles.
- `tests/test_retention_sweeps.py`: the retention table and its periods, every sweep run with its cutoff and batch despite failed items, bounded oldest-first sweeps of invitations, mail and rendered reminder mail, an invitation whose mail a worker holds passed over. `tests/test_account_retention.py`: sessions and abandoned sign-ups.
- `tests/test_dispatch_isolation.py`: real phases against PostgreSQL and a stub broker; a failing plant, region purge or connection does not stop the others or publication and is backed off; the purge budget resumes; one directory request per admitted settlement group and a short retry after a failed lookup.
- `tests/test_retrospective_runner.py` covers dispatch under claim contention, dispatch after newly due EPIAS jobs are created, and isolation of phase failures.
- `tests/test_dispatch_heartbeat.py`: the heartbeat is renewed only after the broker answers. `tests/test_dispatch_recovery.py`: real PostgreSQL session termination and reconnection, `DispatcherStatus` rows written.
- `tests/test_runtime.py`: `dispatch` schedules before sending and repeats pending ids; command modes; non-finite interval; SIGTERM during a cycle; shutdown or existing stop file before the first cycle; repeat until stop. `tests/test_job_kinds.py`: phase order and one stored phase per job kind.
- `tests/test_collection_after_method.py`: a cycle crossing an update time, phase order and the hold within the morning window.
- `tests/test_worker_runtime.py`: queue depth limit, unreadable depth, lost broker connection. `tests/test_operations_contracts.py`: the dispatcher heartbeat age against the delivery lag.
- `tests/test_shutdown_process.py` (dispatch by signal on POSIX, by stop file everywhere), `tests/test_shutdown.py`, `tests/test_dev_launcher.py`.
- Phase publication against a stub broker: `tests/test_notifications_runtime.py`, `tests/test_calibration_runtime.py`, `tests/test_metering_runtime.py`.
- Phase internals: `tests/test_collection_dispatch_isolation.py`, `tests/test_notification_schedule_isolation.py`, `tests/test_notification_recipient_validation.py`, `tests/test_calibration_automation.py` (concurrent dispatchers), `tests/test_plant_training.py`, `tests/test_metering_nightly.py`; status reading in `tests/test_delivery_health.py`.
- Gaps: no test covers duplicate amplification while workers are down or cycle duration against the health lag. No Playwright coverage (no UI).
