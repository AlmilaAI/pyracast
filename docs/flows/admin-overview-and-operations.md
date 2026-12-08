# Console overview, plant list and operations health

A platform administrator with [live MFA proof](admin-console-access.md) opens the console at
`/admin/` to see plant counts by review status, connections needing attention, plants with a
schedule step waiting for them, the location-change queue, recent audit activity and service
health. The console also provides a searchable plant list and an Operations view with dispatch,
queue and provider-request status and the latest collection, email, EPİAŞ and calibration jobs.
The pages write no domain record and make no provider or mail call. Operations reads the message
broker's queue state, and shared middleware touches session rows.

The production review on the overview shows nonzero counts of measured jobs and directory checks waiting or running. The measured backlog excludes settlement jobs awaiting publication. A refusal includes the affected endpoint, its HTTP status or transport outcome, and when any account-wide pause ends. Under Needs attention, each current lookup problem names the reason and links to the plant's production row. Daily plan counts remain available in their own section.

Overview and Operations show alarms for stopped weather history and for plants whose current
history workload has reached 20 requests in a row that yielded no data for records not
missing before. A per-load limit calls for review
in Settings. Each check opens the filtered Plants list and links to
**Preparation → Weather history**.
Preparation shows the current plan's readiness and records awaiting recheck, the applicable
next attempt, and calls in the current or previous displayed load. The no-data alarm asks the
operator to check the archive requests. Retry is available for a genuine stop or access refusal.

## Entry points

- `GET /admin/` -> `pyracast.platform_admin.site.PlatformAdminSite.landing` -> `index` -> `pyracast.platform_admin.read_models.overview_context`, template `src/pyracast/regions/templates/admin/workspace/overview.html`. Schedule steps link to their controls on [Plant schedule (KGÜP)](epias-collection.md#first-kgüp-source-and-coverage).
- `GET /admin/plants/?q=&status=&page=&issue=&location_change=` -> `pyracast.platform_admin.pages.plants` -> `plant_list_context`, template `plants.html`.
- `GET /admin/operations/?issue=&window=&collections_page=&deliveries_page=&metering_page=&calibrations_page=` -> `pages.operations` -> `operations_context` (which calls `work_pages`), template `operations.html` with `work_pager.html` per list.
- Builders: `pyracast.orchestration.delivery_health` (`CHECKS`, `delivery_health`, `listed`, `read_broker`; also used by command `check_delivery_health`, whose dispatcher input is written by `record_dispatch_phase` in `orchestration/dispatcher.py`) and `pyracast.platform_admin.health` (`PRESENTATION`, `summarize_health`). Templates live in `pyracast/regions/templates/admin/workspace/` (`health.html` is included by overview and operations). No SPA screen or `/api/` endpoint is involved.
- The same shell also holds the workspace pages, plant review and settings (`admin-workspace-management`, `plant-approval`, `platform-settings`).

## Sequence

```mermaid
sequenceDiagram
    actor A as Platform admin
    participant V as PlatformAdminSite
    participant W as read_models
    participant H as delivery_health
    participant DB as PostgreSQL
    A->>V: "GET /admin/, /admin/plants/ or /admin/operations/"
    V->>DB: "has_permission: session MFA record and Authenticator row"
    alt not active staff superuser with live MFA proof
        V-->>A: "302 /admin/login/?next=path, then the sign-in hand-off"
    else permitted
        V->>W: "overview_context, plant_list_context or operations_context"
        opt overview or operations
            W->>H: "delivery_health(now), operations also with read_broker()"
            H->>DB: "dispatcher phases, job and mail tables, request attempts"
            H-->>W: "HealthReport"
            W->>W: "summarize_health gives checks, tone, action_url"
        end
        opt plants or operations with an issue of the page's own scope
            W->>DB: "Read the selected check and its filtered rows"
        end
        W->>DB: "overview: status counts, waiting schedule steps, 6 pending, 6 location requests, 8 audit events"
        W->>DB: "plants: annotated regions, 20 per page"
        W->>DB: "operations: one page of 20 per job list, last 24 h and open rows by default, request counts"
        W-->>V: "context dict"
        V-->>A: "200 HTML"
    end
```

## Data

| Table | R/W | What |
| --- | --- | --- |
| `regions_region` | R | Status counts, review queue (oldest pending first, 6), plant list; trashed regions excluded |
| `connections_sitebinding`, `connections_provideraccount` | R | Plants with a provider site at any revision show a connection badge. The binding of the current revision gives its state, and `approved_binding` drives provider health counters and filters. |
| `forecasts_forecastsnapshot`, `forecasts_forecastresult`, `forecasts_collectionjob`, `forecasts_requestattempt` | R | The stale-provider filter lists the newest `forecast` snapshot of the approved binding with a succeeded job and a result. The console also reads the job table and provider requests per binding and UTC day for the last seven days. |
| `forecasts_dispatcherstatus` | R | Per-phase attempt, success, error, duration and published count. Provider checks include active approved plants with enabled accounts. |
| `plants_methodissue`, `plants_plantmethodfacts`, `method_forecasts_methodslotjob`, `method_forecasts_methodcheck`, `hosted_weather_hostedrun` | R | Latest forecast, missing forecasts, late mornings, unreadable weather, and grid cell changes |
| `notifications_notificationdelivery`, `notifications_deliveryrecipient`, `notifications_reminderschedule`, `notifications_reminderrecipient`, `notifications_outboundmail` | R | Delivery rows and recipient counts from the frozen envelope or current candidates. Saved addresses and workspace members are revalidated for the invalid-recipient check. Account and invitation mail contribute outcome counts |
| `metering_epiascollectionjob`, `plants_calibrationrun` | R | EPİAŞ and calibration job tables and counters; rows of trashed plant locations excluded |
| `metering_officialschedulemapping`, `metering_epiasconnection`, `metering_epiasconnectionrevision`, `metering_officialschedulejob`, `metering_officialschedulesnapshot`, `metering_officialschedulebasis`, `metering_schedulediscoveryjob` | R | Schedule mappings and their connection revisions determine eligibility. Jobs, archives, measurement basis confirmations and discovery outcomes determine the administrator's waiting steps |
| `regions_regionlocationchangerequest`, `regions_auditevent` | R | Pending location-change count and queue (6); last 8 events of live plants and of provider accounts |
| `plants_plant`, `accounts_tenant`, `auth_user` | R | Display name (first plant, else region name), company, plant search, actor username |
| `plants_methodissue`, `method_forecasts_methodslotjob` | R | Weather key refusals for the latest live update of an approved plant |
| `django_session`, `usersessions_usersession`, `mfa_authenticator` | R/W (authenticator R) | Session MFA record and gate; `SessionLifetime` refreshes the activity marker (at most once a minute) |

The message broker is read on Operations only (queue message, consumer and dead-letter counts).

## Authorization

- View only: every route passes the console gate (`admin-console-access`): an active staff superuser with MFA evidence for a live authenticator, a proof by the authenticator within the last hour for every request and a recent confirmation for every unsafe one, re-evaluated on every request. The three pages answer GET and HEAD only (`require_safe`); a confirmed POST answers 405.
- No operation or database check exists because no domain record is written. Platform administrators can see workspace and plant names across all workspaces. Operations and the plant page show forecast email recipient counts. `tests/test_console_data_boundary.py` pins the console's protection of customer values and delivery addresses. Sign-in and confirmation belong to `admin-console-access`.

## Failure paths

| Condition | Result |
|---|---|
| Anonymous, member, staff without superuser, inactive, no live MFA proof, or session expired or idle (`SessionLifetime` logs out) | 302 to `/admin/login/?next=...`, then the hand-off back to the requested console path after sign-in |
| POST to any of the three pages | Without a CSRF token 403; a denied visitor gets the 302 above; a permitted administrator without a recent confirmation the 403 confirmation page, otherwise 405 |
| `status` not a review status, `page` or a `<list>_page` invalid, `q` over 200 characters or `issue` over 80 | Status ignored, `Paginator.get_page` gives page 1 for non-numbers and the last page when out of range, long values truncated silently; a `window` other than `all` reads as the default |
| `issue` unknown, or the key of another page's scope (plants take `plants` checks, operations take `collections`, `deliveries`, `metering`, `calibrations` checks) | Ignored: no banner, unfiltered page |
| `issue` is a check of the page's own scope with count 0 | Banner at zero and an empty filtered list or table |
| `issue=dispatch` on operations while all phases are healthy | Ignored |
| Database unavailable | Unhandled 500, nothing renders partially |
| Broker does not answer or a work queue is undeclared | Operations shows a "Message broker not answering" or "Missing message queues" check and "Not declared" instead of counts; the page still renders |
| Dispatcher row missing, or `record_dispatch_phase` itself failed | Phase shown as "Never" or with old timestamps and counted as needing attention |

## Rules and invariants

- The overview, operations and CLI read `HealthReport`. The console uses the dispatcher heartbeat lag (5 minutes, `DISPATCH_LAG`); the CLI accepts `--max-lag-minutes`. The plant list reads only the selected check. A single timestamp and read snapshot supply matching plants, reasons and the filtered banner count. Clearing search filters retains the selected health check.
- Windows: failed, missed, paused, unavailable, partial and mail-authentication outcomes look back 24 hours by `scheduled_for` (outbound mail by `finished_at`, calibrations by `completed_at`); overdue and interrupted work has no lower bound. An active region (approved, enabled account, collection not disabled) is stale when its newest saved forecast `collected_at` is older than 26 hours or missing. A phase is unhealthy when it never succeeded, succeeded before `now - lag`, or carries `last_error`.
- Summary tone and check order follow action, delay and review. Broker, missing queues and dispatcher lead the action checks, in that order. The other checks retain their order within each category. An "Action needed" card tags its review entries "For review". The console omits `saved_forecast_notifications`, `queued_calibrations` and `running_calibrations`. The `paused_notifications` review check links to paused deliveries and leaves `healthy` unchanged. Mail checks link to the outbound mail list of the record browser.
- Counts and lists differ in unit for account checks: `provider_cooldowns` and `blocked_provider_credentials` count provider accounts, the filtered plant list shows every affected region. `invalid_reminder_recipients` counts current schedules. The plant list says why each plant is listed; each Operations list says "Showing first–last of total".
- A weather key refusal at the plant's newest live forecast reference or on its newest finished morning job appears under "Weather data key refused" when it meets the [delivery health cutoff](delivery-health-check.md#rules-and-invariants). The link lists the affected plants and gives the reason for each.
- The plant list and review page show "Latest forecast" from the newest live issued paid forecast at the plant's current coordinates and time zone, or "No forecast yet.". A plant approved in a qualified zone shows "Forecast details missing." in a warning callout on its review page until the method facts are recorded. The stale-provider filter's reason names the last provider forecast or says "No provider forecast yet.".
- Missing forecasts is an action check starting at 06:00 UTC. The affected-plant row names the day without a new forecast and the morning update in plant time. The weather advisories leave `healthy` unchanged. Late weather names the morning count and models. Unreadable weather names the affected models and morning date. Grid changes name the model and UTC run time. See [delivery health](delivery-health-check.md) for the review windows and the operator's `forecast_method_status` command.
- Connection badge precedence: Not configured, Needs attention, Provider delay, Needs validation, Healthy. It describes the binding of the current revision and is independent of approval status and freshness. Forecast email deliveries show their model labels (Preparing, Will retry, Sending, Sent, Not sent, Not known whether sent, Skipped, Cancelled) with no console override. No page offers retry, requeue or resend. Status and error labels come from the translated model vocabularies.
- Operations displays recipient counts as numbers, including `0`. The plant page displays a singular or plural count, or one "No recipients" line when the count is zero.
- The plant list lead says "Find a plant and open it." Every plant review page links to audit, plant events and forecast email history. A plant with provider history also links to collection jobs, request attempts and provider bindings.
- The Overview, Operations and Settings pages have no lead line; the overview stat and filter link of waiting plants say "In review"; health checks and lists name "forecast emails", and the email list is headed "Forecast email history". The recent-work window shows only the "Show all work" link; the all-work window links back with "Show recent and open work".
- Operations lists (`WORK_ORDER`, `OPEN_WORK`): each pages by 20 (`<list>_page`), newest first by `created_at` (collections, calibrations) or `scheduled_for` (emails, EPİAŞ), not the most severe. The unfiltered page shows rows of the last 24 hours by that column plus every open row (collections pending, retry or running; deliveries pending, retry, sending or uncertain; EPİAŞ pending or running; calibrations pending or running) unless `window=all`; the window links keep the rest of the query and start each list again at page 1. A filtered page reads only its own list, with all rows of the check and no window bar; so does the dispatch check, which shows no list.
- The overview counts approved, pending and suspended plants, **Connections needing attention**, and pending location changes (linked to `plants/?location_change=pending`).
- Health lists **Steps waiting for you** ("Customers see an incomplete or paused result until you act.") as an action check with the number of plants; **Review affected plants** opens the plant list filtered by `steps_waiting_for_platform_admin`. There "Why listed" holds one link per step, in order: **Review the plant and units** (plan page, plant and units), **Confirm what the plan measures** (plan page, basis), **Record the outage reference** (plant page) and **Check the plant code** (production data). The counter, the list and the links read one `waiting_steps` decision ([delivery health](delivery-health-check.md#rules-and-invariants)).
- **Recent activity** on a plant page merges the plant's audit events and plant events, newest first, five rows, leaving out automatic calibration rows (scheduled, completed, automatically activated, automatic skipped) without a person. Each row has its label, a detail (the changed field names of a technical details revision or the cause of a disconnect; empty for older rows without them), the person or "Automatic", and the time. The person's role is read in the Records list through the event's `origin`. The Overview's Recent activity stays on audit events.
- **Plant schedule (KGÜP)** appears above **Review queue** when at least one active, approved Istanbul plant has a schedule step waiting for the platform administrator. A single candidate query selects plants with a non-revoked mapping or a discovery job. Each candidate uses the same facts as its schedule page. The links open **Review mapping**, **Confirm basis**, and **Try N days again**, in that order when applicable. Automatic returns and connection setup belong on the individual schedule page.

## Tests

- `tests/test_console_overview_picture.py` checks the plan step links, Turkish wording, workspace access and query counts as plan days and plants are added.
- `tests/test_waiting_steps.py` and `tests/test_admin_health_console.py` check the waiting-step counter, its plant list and links in English and Turkish; `tests/test_admin_workspace.py` checks the merged Recent activity.
- `tests/test_console_actions.py` checks the market pause deadline, links with lookup reasons and the measured backlog.
- `tests/test_morning_update_followthrough.py` covers the morning and grid advisories, dated reasons, filter links and console wording.
- `tests/test_admin_workspace.py`: access matrix across identities, GET pages without provider or mail I/O, status counts, connection badges, operations rows and dispatch phases, oldest-pending queue, plant name fallback.
- `tests/test_console_data_boundary.py` checks recipient counts on Operations and delivery history on the plant page in English and Turkish, including zero and skipped deliveries.
- `tests/test_admin_health.py` (checks, tone, links), `tests/test_admin_health_queries.py` (filters match counter boundaries), `tests/test_admin_health_views.py` (filtered views, labels), `tests/test_admin_health_console.py` (own checks only, empty filtered list, 24 h window and open rows, pages of 20, window links, workers panel, undeclared queues, calibrations, check time), `tests/test_delivery_health.py` (report, phases, query budget, CLI), `tests/test_operation_labels.py`, `tests/test_language.py`, `tests/test_admin_console_wording.py`.
- Playwright `web/integration/admin-csp.spec.ts`: MFA sign-in, overview, link into a filtered operations view, plants search, axe, CSP and 320 px width.
- Gaps: provider-account events on the overview, a permitted POST to the three pages, and any browser check of the overview counts.
