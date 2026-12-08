# Move a site to the recycle bin and restore it

A workspace administrator uses "Delete plant" in plant settings, which soft-deletes the whole site (the region) with its one plant and stops its collection, calibration and reminders. A plant has no trash of its own: it leaves and returns with its location. The recycle bin lists every trashed region and restores it within 30 days if the location is still free. After the deadline the row stays listed with `restore_blocker` set until the dispatcher starts purging it (`trash-retention-purge`).

Moving a plant to the bin disables its production feed, cancels current directory verification and supersedes open collection jobs in the same transaction. The disconnect event names the person who moved it, their `origin` and the cause `bin`. Saved readings and connection revisions remain available for reuse. An eligible declared EIC returns to the usual ownership check after restore. For a legacy feed without a declaration, disabling an enabled feed records that a platform administrator must verify Reconnect after restore. A deliberate EIC clear leaves the old feed disabled without a reconnect action. A manual disconnect stays in force, and the system respects a verified handover to another workspace. The bounded purge removes lookup work together with the plant's other meter history.

Discovery belongs to the connection revision that requested it. Restoring a plant with a blank declared EIC leaves the retired revision's discovery superseded. Verified Reconnect creates a new revision with its own discovery. Both verification and discovery wait for any outstanding market-account Retry-After deadline, including one received while the plant was in the bin.

Binning a plant cancels its open weather load in the trash transaction. An already admitted transport attempt can finish, but its cancelled lease cannot write the response. Restore allows a new plan for the gaps that remain. Both spending counters retain the reservation.

## Entry points

- Screen: `web/src/features/plant/workspace/settings-section.tsx` `SettingsSection` shows `MoveToRecycleBin` (`web/src/features/trash/move-to-recycle-bin.tsx`) under Technical details to admins: a confirmation naming the plant, saying that collection and reminders stop and bin days get no forecasts. It calls the region endpoint; the plant workspace exists only for a region with a plant, so a plantless site cannot be deleted from the web. After the delete the workspace reloads, returns to the portfolio and leaves an Undo notice there (`web/src/features/trash/recent-deletion.tsx`, see `plant-portfolio`). The portfolio's "Recycle bin" button opens `/app/w/{t}/trash/` (`TrashPage`) with `RecycleBin` (`web/src/features/trash/recycle-bin.tsx`). Rows are titled with the plant name. An administrator restores with POST `{}` and sees a "<name> restored." notice with "Open plant". The add-plant wizard also restores a binned plant at the entered coordinates (`site-onboarding`).
- `DELETE /api/tenants/{t}/regions/{r}/` -> `pyracast.api.views.RegionView.delete` -> `pyracast.trash.trash_region`. The plant route answers only `PUT` (405 for `DELETE`).
- `GET /api/tenants/{t}/trash/regions/` -> `pyracast.api.trash.TrashedRegionsView` (paginated, 50 per page, oldest deletion first; rows whose purge has begun are left out). Each row carries `plant_name` (the plant's name, else the location's), `latitude`, `longitude` and `restore_blocker`, `trash_retention_expired`, `location_already_exists` or null, from `trash.restore_blocker`, the function restore raises from.
- `POST .../regions/{r}/restore/` -> `RestoreRegionView` -> `restore_region`. Actor: workspace administrator, throttled under `submission`; no command, job or broker message.

## Sequence

```mermaid
sequenceDiagram
    actor U as Admin
    participant S as Screens
    participant V as API views
    participant T as trash.py
    participant D as PostgreSQL
    U->>S: "Delete plant, confirm"
    S->>V: "DELETE regions/r/"
    alt not admin of the URL tenant, or no CSRF token
        V-->>S: 403
    else admin
        V->>T: trash_region
        T->>D: "lock tenant, recheck admin, lock region and plant, then deleted_at, forecasts stale, meter disabled, open meter jobs superseded, calibrations superseded, deliveries cancelled or uncertain, AuditEvent"
        V-->>S: "204, also when already trashed"
    end
    U->>S: "Restore"
    S->>V: "POST restore/"
    V->>T: restore_region
    T->>D: "lock tenant and region"
    alt purge begun or deadline passed, or location taken
        V-->>S: "400 trash_retention_expired or location_already_exists"
    else restore
        T->>D: "deleted_at and purge_warning_sent_at null, reminder schedule effective_from now, reminder revision plus one, AuditEvent"
        V-->>S: "200 RegionOutput"
    end
```

## Data

| Table | R/W | What |
| --- | --- | --- |
| `accounts_tenant`, `accounts_membership` | R | Tenant row locked `FOR UPDATE`; admin role of the actor |
| `regions_region` | R/W | `deleted_at` set or cleared; restore also clears `purge_warning_sent_at` and reads `purge_started_at`; unique active location per tenant |
| `plants_plant` | R | Locked on trash; one plant per region (`plant_region_uniq`) |
| `notifications_reminderschedule` | R/W | Restore sets the reminder schedule's `effective_from = now` and advances its revision. |
| `notifications_notificationdelivery` | W | Trash: pending and retry become `cancelled`; sending becomes `cancelled` when transmission has not started, else `uncertain` with its lease kept so a late outcome still lands (`definition_trashed`) |
| `forecasts_collectionjob`, `plants_calibrationrun`, `plants_plantevent` | W | Trash: pending, retry, running jobs become `stale`, leases cleared; pending and running calibrations become `superseded` (reason `trashed`) with one `calibration_completed` event each |
| `metering_epiasconnection`, `metering_epiascollectionjob`, `metering_eicverification` | W | Trash disables the feed, supersedes open meter jobs and cancels queued verification |
| `connections_provideraccount` | W | Restore: `revalidation_due_at` brought forward to now when the approved binding awaits revalidation |
| `regions_auditevent` | W | `region_trashed`/`region_restored` |

## Authorization

The recycle bin is available to workspace administrators and to a [support visit](support-visit.md), which deletes and restores while its editing is on.

- View: `RoutePolicy` (`src/pyracast/api/permissions.py`) requires an active administrator membership of the URL tenant for `DELETE` on the region and `POST` on restore. `SessionAuthentication` enforces CSRF (`X-CSRFToken`).
- Operation: every `trash.py` mutation calls `authorize_change(role=admin)`, which locks the tenant row and rechecks the role, so an administrator transfer cannot interleave.
- List: the API and web open the bin to workspace administrators and visits bound to the workspace. A region is fetched by `tenant_id`; a foreign id gives 404.

## Failure paths

| Condition | Result |
| --- | --- |
| Anonymous | 401 `not_authenticated` |
| Not a member, a viewer, missing CSRF token | 403 `membership_required`, `workspace_admin_required`, `csrf_failed` |
| Region outside the URL tenant, or already purged | 404 `not_found` |
| `DELETE` on a plant | 405 `method_not_allowed` |
| Restore at or after `deleted_at + 30 days`, or once a purge has begun (whatever the clock says) | 400 `trash_retention_expired` |
| Restore a region whose coordinates (rounded to 6 decimals) match an active region | 400 `location_already_exists` |
| Restore body with any field (`EmptyInput`) | 400 `invalid_request`, "Something went wrong. Try again." |
| Row lock wait over 5 s (`lock_timeout`) | 503 `busy`, `Retry-After: 1` |
| UI error | Delete: the confirmation stays open with the reason. Restore: error notice and a reload of the bin; a failed Undo shows its alert beside the notice |

## Rules and invariants

- Lock order: tenant, region, plant, EIC and meter connection when present (trash and restore of a legacy feed that was still enabled in the bin). Restore then locks the approved binding's provider account if present. The tenant lock also serializes the location check with `submit_region` and location review. `purge_expired` takes no tenant lock.
- Trash is idempotent and never extends the deadline; restoring a region that is not trashed returns it unchanged.
- Restore is strict (`now >= deleted_at + RETENTION` is expired) while purge is inclusive (`deleted_at <= now - RETENTION`), so no instant is both. `restore_blocker` reads purge state and deadline first, then the location, so a region past its deadline reports expiry even when its location is taken; it is computed in one query for the whole list.
- Restore itself leaves collection jobs stale and calibrations superseded. Provider timing starts at approval. The next dispatch schedules or revives the latest due 05:40 UTC forecast slot (today's or yesterday's) and the history job for any open night window. Cancelled reminder deliveries stay cancelled, and resetting the reminder schedule's `effective_from` to now prevents earlier sends from being scheduled.
- An approved plant still validated with an earlier key makes its provider account's revalidation due at once (`forecasts.revalidation.queue_revalidation`, flow `provider-credential-recovery`). The trash transaction supersedes pending and running meter jobs, clearing their job leases. The account permit remains held until the outstanding request finishes or its permit expires. Clearing `purge_warning_sent_at` lets a region trashed again be warned again.

## Tests

- `tests/test_trash_operations.py`, `tests/test_trash_api.py`, `tests/test_trash_boundaries.py`: effects, same-day collection and dispatch idempotency after restore, deadline boundary, tenant scope, CSRF, concurrent trash, blocked in-flight work, the plant route without `DELETE` or restore. `tests/test_trash_restore_rules.py`: list and restore name the same blocker, deliveries trashed before and during transmission. `tests/test_purge_warning.py`: restore clears the warning.
- `tests/test_eic_lookup.py`: restoring a legacy plant with a blank EIC exposes verified Reconnect, including plants already in the bin at upgrade. A deliberate EIC clear keeps the old feed ineligible.
- `tests/test_site_onboarding.py` (location conflicts, operation level), `tests/test_workspace_authorization.py` (roles). Playwright: `web/tests/recycle-bin.spec.ts` (named rows, restored notice, Undo, failed delete), `web/tests/workspace.spec.ts` (mocked API), `web/integration/workspace.spec.ts` (real backend: plant `DELETE` refused by in-page fetch, then UI site delete and restore).
- Gaps: no 503 test on these routes.
