# Browse platform records in the read-only console lists

A platform administrator who follows a record link in the console, or types a stock Django admin URL under `/admin/{app}/{model}/`, gets read-only lists, detail pages and history pages for 18 platform models. `ReadOnlyAdmin` refuses add, change and delete and mounts only the list, change (view) and history routes. The outcome is a server-rendered page. No application operation, queue job or provider call is involved.

## Entry points

- Model routes from `pyracast.platform_admin.site.site`, mounted by `src/pyracast/urls.py` at `admin/`: `{app}/{model}/` (list), `{id}/change/` (detail, read-only) and `{id}/history/`. Actor: platform administrator (active staff superuser with MFA evidence). Production Traefik routes the whole `/admin` prefix; dev-only `web/next.config.ts` rewrites `/admin/:path*/` (trailing slash only) to Django.
- Capacity saves appear as `Capacity changed` plant events with the revision, operation and before and after rows.
- Links into the lists: the overview's "View all" (audit events), each plant page's "Records" row (`records.region_records`: audit trail, plant events, collection jobs, request attempts, "Forecast email history" and provider bindings, filtered by `?region=<id>`), and the mail health checks (`platform_admin.health.action_url`: outbound emails, `?status__exact=uncertain` for unknown outcomes). The record pages use the product names: "Technical details" with Inverter capacity (MW AC), Meter point, Mounting, Production start date, EIC code and Technical details revision; Workspace administrator and Previous workspace administrator; the mail kinds "Plant not approved" and "Workspace administrator role received" or "moved away"; the mail outcomes Preparing, Will retry, Sending, Sent, Not sent, Not known whether sent and Skipped; a waiting location change "In review".
- 18 registrations in `pyracast.platform_admin.records` `ADMINS`, applied by `register_records`: Tenant, Region, RegionLocationChangeRequest, AuditEvent, PlantEvent, Plant, PlantConfiguration, CalibrationRun, CalibrationActivation, SiteBinding, CollectionJob, RequestAttempt, NotificationDelivery, NotificationSettings, DispatcherStatus, OutboundMail, WorkspaceAdminChange and WorkspaceMemberRemoval.
- Stock `AdminSite` views that stay routed: `{app}/` (`app_index`), `jsi18n/`, `r/{ct}/{obj}/` and the final `catch_all_view`. `PlatformAdminSite.get_urls` replaces `index`, `logout` and `password_change` and drops `autocomplete/` and `password_change/done/`.
- Editing flows (recipient limit, plant setup, approval, location review) live in their own console pages (`platform-settings`, `provider-connection-setup`, `plant-approval`, `change-request-review`), not here.

## Sequence

```mermaid
sequenceDiagram
    actor Op as Administrator
    participant Br as Browser
    participant Site as PlatformAdminSite
    participant MA as ReadOnlyAdmin
    participant DB as PostgreSQL
    Op->>Br: "follow a record link or open a stock admin URL"
    Br->>Site: "GET /admin/{app}/{model}/"
    Site->>DB: "read session, user and mfa_authenticator"
    alt not active staff superuser with live MFA authenticator
        Site-->>Br: "302 /admin/login/?next=..."
    else permitted
        Site->>MA: "list, change or history view"
        MA->>MA: "has_view_or_change_permission"
        alt "POST on change"
            MA-->>Br: "403 PermissionDenied"
        else "object id not found or in a trashed plant location"
            MA-->>Br: "302 to /admin/ with warning"
        else readable
            MA->>DB: "SELECT a page of 100 live rows, search, filter"
            opt history page
                MA->>DB: "read django_admin_log"
            end
            MA-->>Br: "200 stock template"
        end
    end
```

## Data

| Table | R/W | What |
|---|---|---|
| accounts_tenant, accounts_workspaceadminchange, accounts_workspacememberremoval | R | Workspace rows and the two workspace ledgers |
| connections_sitebinding, forecasts_collectionjob, forecasts_requestattempt, forecasts_dispatcherstatus, regions_auditevent, regions_region, regions_regionlocationchangerequest | R | List and detail rows; detail pages also load the rows behind displayed foreign keys |
| plants_plant, plants_plantconfiguration, plants_calibrationrun, plants_calibrationactivation, plants_plantevent | R | Same |
| notifications_notificationdelivery, notifications_deliveryrecipient, notifications_notificationsettings, notifications_outboundmail | R | Delivery lists and details defer `prepared_message` and count prefetched recipients. The delivery detail shows the pinned location revision. Outbound mail shows kind, status, attempts, error and timestamps |
| django_admin_log | R | History pages. Written by workspace creation and rename (`Tenant`) and by recipient-limit changes (`NotificationSettings`), so only those histories hold entries |
| django_session, usersessions_usersession | R/W | Per-request session and MFA evidence; `SessionLifetime` refreshes the activity marker |
| auth_user, mfa_authenticator | R | Role flags and evidence for the site gate |

## Authorization

- All record routes use the [console gate](admin-console-access.md). It checks the platform
  role, live MFA evidence and the applicable proof window.
- Model gate: `ReadOnlyAdmin` returns False for add, change and delete; the routes for add, delete and the `{id}/` redirect do not exist (404), and a POST to `change/` raises `PermissionDenied`. No registration offers an action (`get_actions` is empty) or an editable column. View permission stays stock, which a superuser always has.
- Rows: `get_queryset` applies `LIVE_ROWS`, so every model tied to a plant location leaves out the rows of a trashed location in its list, count, change and history views; rows whose link is empty, such as an account-level request attempt or audit event, stay. A platform administrator can browse permitted rows across all workspaces. Provider accounts, forecast results and production observations have no record-browser registration.

## Failure paths

| Condition | Result |
|---|---|
| Anonymous, inactive, non-staff, non-superuser, no MFA evidence, or session past its idle or absolute lifetime | 302 to `/admin/login/?next=...`, then the hand-off (`/app/?next=<path>`) |
| POST to `change/` | 403 |
| `add/`, `{id}/`, `{id}/delete/`, `autocomplete/`, `password_change/done/`, a Region `setup/` alias, forecast result and production observation routes | 404 (unrouted, answered by the catch-all) |
| Unknown object id on change or history, or an object of a trashed plant location | 302 to `/admin/` with a stock "doesn't exist" warning |
| Unknown path under `/admin/` | 404, or 301 when the path plus a slash resolves |
| Invalid value for a declared list filter | 302 to the list with `?e=1`; if `e=1` is already present, the stock "Database error" page |
| List filter outside the declared filters, or disallowed `_to_field` | 400 (`SuspiciousOperation`) |
| `r/{ct}/{obj}/` | 404 for every model (none defines `get_absolute_url`) |
| `?region=` that is not the id of a live location | The plant location filter is not offered and the list is unfiltered |
| Concurrent request on the same session | 503 HTML page with `Retry-After: 1` (`SessionRequestSerialization`) |

## Rules and invariants

- Only `pyracast.platform_admin.site` is mounted. `django.contrib.admin` runs as `SimpleAdminConfig`, so nothing is autodiscovered and the default admin site stays empty: users, emails, MFA factors and sessions cannot be browsed.
- Lists use stock paging (100 rows). The audit, plant event, plant, binding, job, attempt and delivery lists skip the full result count; the audit and delivery lists join what they display, so their query count does not grow with the rows.
- History pages hold entries only for `Tenant` and `NotificationSettings`; `AuditEvent` and `PlantEvent` are the real trail for plants. The two workspace ledgers name their change in one sentence (`__str__`).
- List filters accept declared field paths, exact parameter names of declared custom filters and lookups on the date hierarchy field. The plant location filter (`region_filter`) offers only the one live location the link names.
- The forecast email list has a Plant column and the detail shows the same field. Both use the first plant's name or the location name when no plant exists, as Operations does. The list searches both names. Both views show the recipient count from the frozen envelope once transmission starts or from the unrevoked candidates beforehand.
- The calibration list shows plant, status, assessment, factor and creation time. The record adds the window, requester, completion time, attempts, error and reason codes. Both queries defer the dataset manifest and the snapshot and incident revision references.
- Plant event records show plant, action, actor, time and the keys allowed for that action by `plants.events.CONSOLE_PLANT_EVENT_DETAILS`. The customer's upload filename stays private.

## Tests

- `tests/test_record_browser.py`: each curated list opens, the plant page links to filtered records, an unknown location keeps the list unfiltered, audit query counts stay constant and workspace ledger rows identify their changes.
- `tests/test_console_records.py`: every model with a `LIVE_ROWS` entry leaves out the records of a trashed plant location while account-level attempts and provider-account events stay; change and history of a trashed region redirect to `/admin/`.
- `tests/test_routed_surface.py` `test_console_offers_no_bulk_or_raw_write_actions`: no actions, POST on `change/` 403, add, delete, `{id}/`, `setup/`, `autocomplete/` and `password_change/done/` 404, default admin site empty.
- `tests/test_notification_admin.py` (plant display and location fallback in both languages, search by either name, no address matches, recipient counts, fixed delivery query count and read-only settings page), `tests/test_admin_workspace.py::test_delivery_admin_displays_shared_schedule_without_edit_permission`, `tests/test_public_data.py::test_provider_accounts_are_not_registered_in_admin`, `tests/test_admin_health.py` (mail checks link to the outbound mail list), `tests/test_api.py` (`test_fixture_workflow_and_freshness`, `test_mfa_and_admin_read_only_boundaries`), `tests/test_account_security.py` (`test_mfa_evidence_is_bound_to_current_user_and_live_authenticator`).
- `tests/test_console_data_boundary.py`: route and model inventory, bilingual lists, details and histories with seeded customer data, zero marker search results across the record, Plants and Workspaces lists, rejection of undeclared filters, declared filters and the uncertain-mail link, event detail visibility, calibration reasons and deferred columns, and retention of operational fields and workspace addresses.
- `test_the_console_refuses_filters_on_hidden_values` and `test_each_console_record_list_allows_only_its_declared_filters` pin the filter boundary. `test_the_plant_event_record_shows_operational_details` pins the allowed production event details. `test_calibration_pages_leave_large_inputs_unselected` checks the list and detail SQL.
- Gaps: the stock record pages have no browser test. `web/integration/admin-csp.spec.ts` covers console navigation, Operations and the plant page. The shortcut route is probed with a plant record.
