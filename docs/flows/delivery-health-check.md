# Collection and delivery health report

The host watchdog (at most every five minutes), an operator running `pyracast check_delivery_health`, and a platform administrator opening the console Overview or Operations read `orchestration.delivery_health.HealthReport`. Filtered Plants evaluates only the selected check. The report reads dispatcher progress, collection, reminder, outbound mail, EPIAS and calibration jobs, provider accounts, regions and reminder schedules, morning forecasts, weather checks and grid metadata, and broker queues. It is healthy only when every alarm counter is zero, every dispatcher phase succeeded within the allowed lag, the broker answers and every work queue is declared. The command prints the report as JSON, lists raised alarm counters in `alarms` and exits nonzero when unhealthy, also when only steps wait for the platform administrator; no release step reads it. The watchdog splits a failing report: `steps_waiting_for_platform_admin` becomes one `pyracast_steps_waiting_for_platform_admin` event, everything else one `pyracast_delivery_unhealthy` event.

## Entry points

- Command `check_delivery_health [--max-lag-minutes N]` (`pyracast.orchestration.management.commands.check_delivery_health`, `Command.handle`). Default lag 5, values below 1 are rejected. It reads the broker, then the database inside one transaction with `statement_timeout` 10 s.
- Watchdog `deploy/watchdog.py` `check_delivery` (systemd `pyracast-watchdog.timer`): runs `docker compose exec -T api pyracast check_delivery_health` at most every 300 s (the mtime of `/var/lib/pyracast/delivery-checked`), as its own step under the watchdog's 210 s deadline; it runs only when no `release-blocked` marker exists and `pyracast.service` is active, and whatever the restart step found.
- Console `GET /admin/` (`PlatformAdminSite.index`, `overview_context`), `GET /admin/operations/?issue=<key>` (`pages.operations`, `operations_context`, which also reads the broker), `GET /admin/plants/?issue=<key>` (`pages.plants`, `plant_list_context`, which lists the plants of one check without computing the report). The console always uses the fixed 5 minute lag.
- Producer of the phase rows: `pyracast dispatch --loop` (flow `dispatcher-cycle`). The checks themselves are the table `orchestration.delivery_health.CHECKS`, one condition per key. The filtered plant list reads membership and reasons in one snapshot. No customer frontend (`web/`) screen is involved.

## Sequence

```mermaid
sequenceDiagram
    participant D as Dispatcher
    participant W as Watchdog or operator
    participant C as Command
    participant A as Admin site
    participant H as delivery_health
    participant B as RabbitMQ
    participant DB as PostgreSQL
    participant L as Cloud Logging
    loop each cycle and each phase
        D->>DB: "record_dispatch_phase upsert DispatcherStatus"
    end
    W->>C: "exec api pyracast check_delivery_health"
    C->>B: "read_broker: passive declare of each queue and its dead-letter queue"
    C->>H: "now, lag, broker"
    H->>DB: "phases, jobs, mail, accounts, regions, forecasts, schedules, requests, morning checks and weather grid metadata"
    H-->>C: report
    C-->>W: "JSON alone on stdout, log records on stderr"
    alt non-zero exit
        C-->>W: "CommandError or crash, exit 1"
        opt steps waiting for the platform administrator
            W->>L: "pyracast_steps_waiting_for_platform_admin plants"
        end
        opt anything else fails, or no step waits
            W->>L: "pyracast_delivery_unhealthy alarms, dispatch_phases, broker_unreachable, missing_queues"
        end
    end
    opt exec outlasts the watchdog deadline
        W->>L: "pyracast_watchdog_step_failed step=delivery outcome=timeout"
    end
    A->>H: "GET overview or operations, lag 5 min"
    H-->>A: report
    A->>A: "summarize_health, hide zero counts"
    A->>DB: "operations: job lists, filtered when the issue key is listed"
    opt plants page and issue key is listed
        A->>DB: "Read the chosen check once in the plant-list snapshot"
    end
```

## Data

| Table | R/W | What |
| --- | --- | --- |
| `forecasts_dispatcherstatus` | R (W by dispatcher) | One row per phase: attempted, succeeded, last error code, `duration_ms`, `published`; the Operations workers panel shows them |
| `forecasts_collectionjob`, `metering_epiascollectionjob`, `plants_calibrationrun` | R | Waiting, running or last-24h failed jobs of regions outside the trash |
| `notifications_notificationdelivery` | R | Waiting, sending or last-24h deliveries; the unavailable, partial and saved-forecast checks read the typed `forecast_kind` and `forecast_complete`. The delivery table of `delivery_health.TABLES` defers `prepared_message`, so no check or console list selects the rendered mail |
| `notifications_outboundmail` | R | Waiting, sending, last-24h failed and uncertain mail |
| `notifications_reminderschedule`, recipient rows and ties, `accounts_membership`, `account_emailaddress` | R | Enabled schedules of active regions approved at their current revision; recipients validated in Python after at most three statements for all tenants, members read only for workspaces whose schedules include them, tie an address or are not sent hidden; a plant also counts as invalid when that read of people holds an address that is not plain (`notifications.operations.invalid_recipient_region_ids`) |
| `connections_provideraccount` | R | Cooldown and authentication-failed revision of enabled accounts used by approved regions |
| `regions_region`, `connections_sitebinding` | R | Approved active regions and validated credential revision. Provider checks apply to enabled accounts, including accounts with quota one. |
| `forecasts_forecastsnapshot`, `forecasts_forecastresult` | R | Newest succeeded (job status) published forecast per binding |
| `plants_methodissue`, `method_forecasts_methodslotjob` | R | Weather key refusal at the newest live update. Issued live rows at the due morning reference drive the missing-forecast alarm |
| `plants_plantmethodfacts`, `method_forecasts_methodcheck` | R | Enrolment, distinct mornings with late weather, and unreadable weather runs |
| `hosted_weather_hostedrun` | R | Stored model grid cell and elevation changes per requested point |
| `forecasts_requestattempt` | R | Provider requests per binding and UTC day over seven days |
| RabbitMQ queues | R | Message, consumer and dead-letter counts per work queue (`background.broker.queue_states`) |

For a reminder with a published method forecast for tomorrow, the same counters use `current` for
the latest update at or before the send, `saved_complete` for an older issue and `unavailable` when
there is no eligible issue. `saved_partial` applies to Solcast snapshots.

## Authorization

- Command and watchdog: no application check. Access is shell or Docker access on the host.
- Console views: each route is wrapped in `admin_view` (index through Django's own wrap), so it passes the console gate (`admin-console-access`): an active staff superuser with MFA evidence for a live authenticator, a proof by the authenticator within the last hour for every request and a recent confirmation for every unsafe one. Others are redirected via the admin login to `/app/?next=/admin/`.
- The printed report holds `checked_at`, counts, phase names and queue counts only, no error codes, tenant data, addresses or keys (key and invalid address absence pinned by tests). The Operations page adds phase error codes (exception class names, `items_failed:<n>` or `collection_regions_failed:<n>`), company and plant names and forecast email recipient counts for the platform administrator.

## Failure paths

| Condition | Result |
| --- | --- |
| Any alarm counter above zero, any phase missing, failed or older than the lag, an unreachable broker or a missing work queue | JSON printed, `CommandError` "Collection or notification delivery needs attention.", exit 1 |
| `--max-lag-minutes` below 1 | `CommandError` before any query |
| Broker does not answer | Logged as `health_broker_unreadable`; `broker.reachable` false, report unhealthy even when every phase succeeded; the read tries once more on a fresh connection |
| A queue the broker has not declared | Its channel closes alone; the queue reads as `missing` (counts `null`, `dead_letters_missing` for the dead-letter queue) while other counts stay. A missing work queue fails the report (nothing consumes it); a missing dead-letter queue does not |
| Database unreachable | Unhandled exception, exit 1, no JSON (watchdog sees it as unhealthy); console page fails with a server error |
| A statement runs longer than 10 s | The command fails inside its slot, exit 1 |
| Command outlasts the watchdog's remaining time | `TimeoutExpired`, event `pyracast_watchdog_step_failed` with `step=delivery` and `outcome=timeout`, exit 1 |
| Non-zero exit inside watchdog, a step waiting | Event `pyracast_steps_waiting_for_platform_admin` (WARNING) with `plants`, the waiting count, and no other field. `pyracast_delivery_unhealthy` follows only when another alarm, an unhealthy phase, an unreachable broker or a missing queue remains, its `alarms` without the waiting key; each event has its own alert policy |
| Non-zero exit inside watchdog, no step waiting | Event `pyracast_delivery_unhealthy` with the report's `alarms`, `unhealthy_dispatch_phases` (as `dispatch_phases`), `broker_unreachable` and `missing_queues`; other steps continue. Stdout that is not a report object with those fields, or whose `broker.queues` is not a mapping of queue states, gives `outcome: unreadable` with `exit_status`. Stderr is not parsed |
| `?issue=` key is unknown or on another page's scope | Page renders unfiltered, without a filter banner |
| A recognized plant check currently has no matches | The filter banner stays and the plant list is empty |
| Operations `?issue=` for a plant-scoped key | Every job and dispatch section is hidden (section derived from the link fragment) |

## Rules and invariants

- **Steps waiting for the platform administrator.** `steps_waiting_for_platform_admin` counts approved plants outside the trash where a customer sees an incomplete or paused result until the platform administrator acts. `orchestration.waiting_steps.waiting_steps(now)` alone decides; the counter, the filtered plant list and its per-step links read it. The reasons (`WaitingStep`, in console order):
  - `plan_link_review`: the plan link needs a person (`schedule_steps(...).review`); link to the plan page's plant and units.
  - `plan_basis_unconfirmed`: stored plan days wait for the measurement basis (`schedule_steps(...).basis`); link to the basis panel. Missed plan days alone are not a step.
  - `outage_reference_missing`: the current configuration's outage scan reports `reference_unverified` and measured production a benchmark could use exists (`reference_evidence_exists`: at least 48 valid hours with energy in three ISO weeks, from the floor `record_outage_reference` uses, without the configuration floor). Link to the plant page; the reference is recorded with the host command ([outage management](outage-management.md)).
  - `plant_code_unresolved`: the current declaration's lookup failed, found nothing, found several plants or holds a manual error (`unresolved_plant_codes`, also the Overview's production list); link to the plant's production data.

  The check rides in the plants aggregate: one plant query annotated for the three sources, then a fixed number of statements per plan-linked plant (`schedule_steps`) and per outage candidate (one measurement read). Plants with neither add nothing.
  A further reason needs a `WaitingStep` member, its decision in `_plant_steps` (and its source in the candidate query) and its label and link in `platform_admin.read_models.STEP_ACTIONS`; the check, the event, the console item and the watchdog stay unchanged.
  States with their own alarm (weather history, provider keys, weather key, recipients, missing forecasts), a manual hold and missed plan days are not steps.
- Delayed production collection counts overdue foreground jobs. Initial historical jobs can wait
  for their turn on the shared worker. Expired leases and failed collections keep their own checks.

- The dispatcher records separate heartbeats for **Plant preparation / Santral hazırlığı**, **Background work / Arka plan işleri** and **Outage detection / Kesinti tespiti**. An idle background phase records zero publications. The watchdog checks the shared `outages` queue separately from the outage heartbeat.
- `weather_history_stopped` alarms for active plants with stopped history, including any open load
  under global access refusal. `weather_history_no_data` alarms once per active, currently approved
  region whose latest load matches the current history scope and has reached the threshold of 20
  consecutive paid history responses yielding no data for keys without an earlier receipt; a due
  recheck that misses again does not count. The latest load can be finished. The alarm stays active
  until a validated history response clears it or the scope ceases to apply.
  `weather_history_load_limit` is advisory and includes an open limited load with remaining work
  when its reservations reach the configured per-load cap. A monthly-only wait does not count.
  Each filtered list uses its check's scope and links to the plant preparation row.
  [Method status](method-issues.md) shows individual shadow jobs, issue outcomes and the effective
  series for each of the next three local dates starting today.

- Unhealthy phase: no row, `succeeded_at` null or older than `now - lag`, or non-empty `last_error`. A failed run keeps the earlier `succeeded_at`; a failed status write leaves the row to go stale. A phase that records `items_failed:<n>` is unhealthy.
- Waiting work is `pending` or `retry` with `available_at` older than the lag for collections and reminders, and `pending` only for EPIAS jobs, which have no `retry` status. Interrupted is `running` or `sending` with an expired lease (a null lease on those statuses cannot be stored). A calibration run is overdue a lag after its claim may take it, and never before a lag after it started waiting (`available_at`, set at creation and at each requeue; null reads as its creation).
- Failed and uncertain outcomes and delivery-shaped counters look back 24 hours by scheduled or finish time. A later success does not clear them.
- `weather_key_refused` alarms once per approved plant outside the trash when an issue at its newest live reference records a refusal and was issued at or after the 24-hour cutoff. This includes issues committed after the report start. A newer live reference without a refusal or an issue aging past the cutoff clears the issue alarm. Past-day calculations are excluded.
- The newest finished morning job can also raise the alarm if it recorded a refusal and finished at or after the cutoff, including when it issued nothing. A newer succeeded or failed morning without a refusal clears the job alarm. Pending and stale jobs leave it in place until the cutoff passes its finish time.
- `tomorrow_missing` becomes an alarm at 06:00 UTC for an enrolled plant whose current location was approved by the 05:40 UTC reference. A paid live issue for the current location and next local day clears the alarm when its reference is at or after that morning's reference, including an issue saved by a catch-up. Until the next deadline, the console names the day without a new forecast and that morning's update time in the plant's time zone.
- `morning_weather_late` is advisory from three distinct late mornings among the latest 14 and leaves `healthy` unchanged. It reads nonempty `late_days` from completed checks. A refused (400), empty or incomplete run can mark a day late. The Plants filter names the models that contributed to the count.
- `weather_unreadable` is advisory and leaves `healthy` unchanged. It lists unreadable gate runs for the latest morning whose 05:55 UTC check is due, once the plant's check is recorded. A later readable result for that model and run clears the finding. Request failures carry the finding forward until the next morning.
- `weather_grid_cell_changed` is advisory for stored grid cell or height changes in the last 14 days and leaves `healthy` unchanged. It uses [hosted weather metadata](hosted-weather.md#storage-and-reuse) for active approved regions with a plant, without contacting the provider.
- The console lists action checks first, then delay and review, keeping their order within each category. Broker, missing queues and dispatcher lead the action checks. Review entries show "For review" on an "Action needed" card.
- Run `forecast_method_status` for a plant listed under missing forecasts or late weather. It shows issues by reference and records the outcomes of each morning check.
- Informational counters never affect `healthy`: `saved_forecast_notifications`, `paused_notifications` (last-24h `skipped` deliveries with `recipient_limit_exceeded`, `no_recipients` or `invalid_recipient`, so a customer's own over-limit or empty list does not page the operator) and `queued_calibrations` and `running_calibrations`. A stored invalid address still raises `invalid_reminder_recipients`, which is an alarm. The console still lists paused deliveries as "review", and cooldowns as "delay".
- Outbound mail: `overdue_outbound_mail` (waiting past the lag, or sending with an expired lease), `failed_outbound_mail` and `uncertain_outbound_mail` (last day, never resent) are alarms; the console links them to the outbound mail admin list, the uncertain count to the list filtered by `status=uncertain`.
- A region is stale when it is approved, on an enabled account, not switched off by its schedule, and its newest succeeded published forecast is missing or older than 26 hours; a region whose first forecast job is still open is watched by the job checks instead. Collection, email and metering rows of trashed regions are excluded; a plant has no trash of its own.
- Counter and console list use one condition per key; cooldown and blocked-credential counters count provider accounts while their links list every affected region. Calibration alarms are overdue, interrupted and failed runs. Queue counts are informational.

## Tests

- `tests/test_morning_update_followthrough.py` pins the deadline, catch-up, eligibility, review reasons and bounded grid reads.
- `tests/test_delivery_health.py`: phases, counters, leases, credential rotation, recipients, paused deliveries, command JSON and exit, per-statement bound, bounded query budget. `tests/test_delivery_health_contract.py`: every printed key with its type. `tests/test_health_report.py`: calibration checks, provider requests, the broker section (unanswered, lost connection, undeclared and dead-letter queues), stale plants, event mail, the lag argument, a fixed statement count whatever the tenants.
- `tests/test_health_checks.py` and `tests/test_admin_health.py` (presentation, summary and categories), `tests/test_admin_health_queries.py` (each issue filter equals its counter, 24 h boundary), `tests/test_admin_health_views.py` and `tests/test_admin_health_console.py` (filtered pages, dispatch and workers panels, queues), `tests/test_admin_workspace.py` (non-admins redirected, no provider or email I/O on GET), `tests/test_language.py` (Overview and Operations render in Turkish). Playwright: `web/integration/admin-csp.spec.ts` (filtered Operations page under CSP).
- `tests/test_delivery_metadata.py`: the checks and the console read the typed metadata of deliveries whose rendered mail was cleared, and no health or history query selects `prepared_message`.
- `tests/test_deployment_watchdog.py`: the delivery check runs at most every five minutes, a non-zero exit writes `pyracast_delivery_unhealthy` with the failing fields or `outcome: unreadable`, waiting steps write their own event and never the delivery one alone, and a timeout still lets the other steps run.
- `tests/test_waiting_steps.py`: for each reason the counter, `listed()`, the filtered plant list and its links agree; each clears after the person acts; states outside the class raise nothing; the outage evidence gate; the per-plant statement cost. `tests/test_operations_contracts.py`: only the watchdog runs the command under `deploy/` and `.github/`, and its waiting key equals the check key.
