# Onboard a site: location plus plant submitted for approval

A workspace administrator adds a plant in two steps (Location and Plant). The wizard offers a matching plant from the recycle bin before checking availability. A duplicate location offers to open the plant that holds it. The final request creates a `pending` region, its plant and a typed technical declaration (`PlantSubmission`) in one transaction. A region that exists without a plant completes setup through the plant endpoint in one step. A platform administrator can add the same site for a workspace in the console. A declared EIC creates one pending directory check in that transaction. The background worker can check the EIC while the site waits for [provider connection setup](provider-connection-setup.md) and [plant approval](plant-approval.md).

## Entry points

- `web/src/features/portfolio/portfolio.tsx` `Portfolio`: the admin-only "Add plant" button renders `web/src/features/portfolio/plant-onboarding.tsx` `PlantOnboarding` and, on success, refreshes the workspace and opens the new plant. Steps and refusal targets: `onboarding-steps.ts`; coordinates, pasted pairs and the bin match: `site-location.ts`, `coordinate-field.tsx`. A new plant reads `GET trash/regions/` for the bin offer and restores through `POST regions/{r}/restore/` (`plant-trash-and-restore`).
- `web/src/features/plant/plant-site.tsx` `PlantSite` opens the single Plant step for an administrator finishing a stored location. The name is prefilled and the stored coordinates are displayed. A pending location uses "Send for approval". An approved or rejected location uses "Save technical details". A rejected location also tells the administrator to send the plant for approval again after saving. Members see who can finish setup, and a location with `edit_blocked_reason` displays its reason.
- `POST /api/tenants/{t}/sites/` -> `pyracast.plants.site_api.SitesView.post` (`SiteInput.parameters()`, `SiteInput.location()`) -> `pyracast.plants.sites.submit_site`. Actor: workspace administrator.
- `POST /api/tenants/{t}/regions/{r}/plants/` -> `pyracast.plants.api.PlantsView.post` -> `pyracast.plants.operations.create_plant`.
- Console: `GET|POST /admin/workspaces/{id}/plants/new/` -> `pyracast.platform_admin.plants.new_plant` (`SiteForm`, validated through `SiteInput`) -> `submit_site(Platform(user), ...)`, then a redirect to the plant's review page (`/admin/plants/{id}/`). Actor: platform administrator.
- Commands and smoke: `configure_plant` without `--plant-id` calls `create_plant` for an existing region (actor `--username`; with `--plant-id` it revises, see `plant-configuration-revision`). `fixture_demo` calls `submit_region` and `create_plant`. `deploy/smoke.sh` calls `submit_region` with platform authorization. `submit_region` has no API route.
- Reads: `GET sites/` and the portfolio polling are `plant-portfolio`.

- `POST /api/tenants/{t}/sites/location-check/` checks the coordinates before a save. Workspace administrators receive `204` for an available point, `location_already_exists` with the existing `region_id`, or a field error. The check leaves the workspace records unchanged.

## Sequence

```mermaid
sequenceDiagram
    actor A as Administrator
    participant UI as PlantOnboarding
    participant V as SitesView
    participant Op as submit_site
    participant DB as PostgreSQL
    A->>UI: "fill the location step"
    alt a restorable binned plant at the same rounded coordinates
        UI-->>A: "offer Restore name or Add new plant"
        A->>UI: "Restore: POST restore, refresh, open the plant"
    end
    UI->>V: "POST sites/location-check/ after the recycle-bin read"
    V-->>UI: "204, or a location refusal"
    A->>UI: "fill the Plant step and send for approval"
    UI->>V: "POST sites/ with X-CSRFToken"
    V->>V: "session auth and CSRF, route policy, submission throttle, SiteInput, PlantParameters"
    alt not signed in, not admin, throttled or invalid body
        V-->>UI: "401, 403, 429 or 400"
    end
    V->>Op: "actor, tenant_id, PlantParameters, location"
    Op->>Op: "check name, derive the zone and check the location"
    Op->>DB: "BEGIN, lock tenant, check admin and six-decimal location, insert region, audit region_created"
    Op->>DB: "lock tenant again, lock region, check no active plant, insert plant, submission, event"
    alt duplicate location or lock timeout
        Op-->>V: "error, whole transaction rolled back"
        V-->>UI: "400 (location_already_exists with region_id) or 503"
        UI-->>A: "earliest step with a refused field opened and focused, or the error notice; Open existing for a held location"
    end
    Op->>DB: "re-read through site_queryset, then COMMIT"
    V-->>UI: "201 SiteOutput with nested plant"
    UI->>UI: "refresh workspace, open /plants/id/forecast/"
    Note over UI,V: "existing region: POST regions/{r}/plants/ to PlantsView and create_plant, one Plant step, 201 PlantOutput"
```

## Data

| Table | R/W | What |
| --- | --- | --- |
| `accounts_membership`, `auth_user`, `accounts_tenant` | R, tenant `FOR UPDATE` | Administrator check (route policy and operation), per-workspace lock |
| `regions_region`, `plants_plant` | R/W | Region insert (`status=pending`, `revision=1`, coordinates rounded to 6 decimals), duplicate probe, `FOR UPDATE` in `create_plant`; plant insert after an active-plant probe, named from the request's `name` |
| `plants_plantsubmission`, `plants_plantevent` | W | `update_or_create` of the technical declaration (later edits by `revise_plant`); event `submission_saved`; `updated_at` is shown as "Last changed" on the review page and decides nothing |
| `metering_eiclookup` | W | A nonempty declared EIC starts a pending lookup keyed by the plant and its final parameter revision |
| `plants_plantcapacity`, `plants_plantcapacityrow` | W | Capacity revision 1 and its initial row are saved with the declaration |
| `plants_plantconfiguration`, `plants_plantevent`, `plants_calibrationrun`, `connections_sitebinding`, `connections_provideraccount`, `metering_epiasconnection` | R/W | Scoped endpoint on a region approved at its current revision only: configuration revision 1 (with the approved site binding, if any), event `configuration_created`, and history scheduling for an existing enabled feed |
| `regions_auditevent` | W | `region_created` ("Plant sent for approval") once per region `submit_region` creates, rolled back with a failed site |
| `django_session` | R/W | Session authentication under a per-session advisory lock |

## Authorization

- Authentication: `SessionAuthentication` with CSRF; `deliver` in `web/src/lib/api/lane.ts` sends `X-CSRFToken` on every change.
- Route policy (`pyracast.api.permissions.ROUTE_POLICIES`): `sites/` POST and `regions/{r}/plants/` POST are admin routes, admitted only for an active administrator of `tenant_id`; `sites/` POST is throttled under `submission` (30 per hour and user). `PlantsView.post` then resolves the region in the tenant (`plant_queryset`), so an unknown or trashed region is 404.
- Operation: `authorize_change` (`pyracast.accounts.authorization`) in `submit_region` and `create_plant` locks the tenant and re-checks the role. `submit_site` runs both. The console and the local debug command `fixture_demo` pass `Platform(user)`, which requires an active staff superuser and locks the tenant. The console's own gate is in `admin-console-access`.
- Database: `region_tenant_location_uniq`, `plant_region_uniq`, `plantsubmission_*_chk`, `region_latitude_chk`, `region_longitude_chk`, `region_status_chk`.
- Support visit: `sites/` POST, `sites/location-check/` POST and `regions/{r}/plants/` POST are closed (`permission_denied`); the check serves only a save.
- UI: the button and wizard are admin-only (`canManage`) as a convenience only.

## Failure paths

| Condition | Result |
| --- | --- |
| Not signed in | 401 `not_authenticated` |
| Bad CSRF token | 403 `csrf_failed` |
| Not a member of the tenant / member who is not an administrator | 403 `membership_required` / 403 `workspace_admin_required` |
| Over 30 submissions or location checks in an hour | 429 `throttled` with `Retry-After` |
| Unknown or missing field, name blank, over 200 characters or holding a NUL character (`regions.operations.require_name`), latitude or longitude out of range, capacity zero or negative, invalid mounting, EIC or dates | 400 `invalid_request`, `fields` keyed by field (an unknown field or a body that is not an object names no field) |
| A point outside the supported outline (`regions.zones.zone_at`) | 400 `invalid_request`, `fields.latitude` |
| Same tenant, same six-decimal coordinates as an active region | 400 `location_already_exists`, body `LocationRefusal` with the holder's `region_id`; the wizard offers to open it |
| Region already has an active plant (scoped endpoint, concurrent submit) | 400 `location_already_has_plant` |
| Scoped endpoint with unknown, foreign or trashed region | 404 `not_found` |
| Scoped endpoint on a suspended region | 400 `plant_edit_blocked` with the reason, no plant row; the screen shows the reason instead of the wizard |
| Tenant or region lock not granted within 5 s | 503 `busy`, `Retry-After: 1`; a deadlock is 503 `database_conflict`, a statement over 60 s 503 `request_timeout` |
| Another request of the same session holds its advisory lock over 5 s | 429 `session_busy`, `Retry-After: 1`; the browser repeats a request once |
| Console: invalid form, or the operation refuses | 400 page with the field errors; a duplicate location reads "This workspace already has a plant at this location."; a lock failure saves nothing and returns to the console page with a message |
| Any failure inside `submit_site` | Region, audit row, plant and submission all rolled back; the wizard opens the earliest step holding a refused field and focuses its first refused field, else focuses the error notice, which also lists refused fields no step shows (a message that repeats it is shown once); every field is kept |
| A failed restore from the bin offer | The offer stays with the reason and focus returns to its restore button |

## Rules and invariants

- Lock order: tenant row, then (new) region insert, then tenant again (already held) and region row `FOR UPDATE`, then plant insert. The tenant lock serializes concurrent submits; the unique indexes are the backstop (an `IntegrityError` is not mapped and would be a 500).
- Location identity is the tenant plus latitude and longitude rounded half away from zero to six decimals, ignoring trashed regions. Stored coordinates are the rounded values; the bin offer compares with the same rounding (`site-location.ts` `canonicalCoordinate`) and offers the most recently deleted restorable plant at the place, saying how many more share it.
- The required panel capacity and export limit become [the first capacity row](plant-capacity.md). The required production start is a plant-local day at or before today. `capacities_from` defaults to production start and must be between production start and plant-local today, inclusive.
- `save_locked_plant_parameters` decides the shape: a suspended region is refused by `operations.plant_edit_block`. A region approved at its current revision gets configuration revision 1 at once, with or without a site binding and with no plant-approval step; any other region stores a `PlantSubmission` and no configuration.
- Through `sites/` and the console one `name` names both region and plant; through the scoped endpoint the plant takes the form's name. A later plant rename records `plant_renamed` and, when the region name differs, also renames the region and records `region_renamed`.
- Plant values are one `PlantParameters` built in the view from `PlantInput` before any transaction, and `submit_region` checks the location, zone and name before it writes, so a bad plant never leaves a region.
- The console asks for production start before the first capacity date. Declaration field refusals put the specific text under `fields` with the shared `invalid_request` message.
- The declaration migration checks points and stored zones for every region, including trashed regions, and every pending location request before changing the schema.
- Latitude and longitude use the decimal keypad on phones. Paste a negative coordinate on a keypad without minus. Editing accepts digits, one leading minus and one comma or point, up to six decimal places. An invalid edit restores the preceding draft and selection immediately, or when composition ends. A valid single paste replaces the field, and a latitude-first pair pasted into either field replaces both. Separate the values with a semicolon, a comma followed by space, or whitespace. A bare comma separates a pair when both values have a point or the second starts with a minus. Valid pastes round to six decimal places. A refused paste leaves the values in place and announces an inline error until the next edit or blur. Paste and blur use the page's decimal mark. Stored values display at least four decimal places. The console applies the same field rules and keeps server validation in `SiteForm`.
- The server derives Europe/Istanbul for points inside or on the boundary of the stored outline using the six-decimal coordinates it saves. Creation checks availability again under the workspace lock.
- A plant declares fixed or single-axis tracking mounting and may give an EIC. The normalization rule removes spaces and invisible characters (Unicode Z, Cc and Cf) and upper-cases ASCII letters; a code is then refused for any character outside A-Z, 0-9 and hyphen before its length of 16 is checked. A new code must also have the code's shape and a matching last character (`eic.check_eic`), else it is refused with "This code looks mistyped. Check each character." The field runs the same rule on the vectors both suites share (`web/tests/support/eic-cases.json`), shows the refusal when it is left or a send is tried, and warns, without refusing, when an accepted code does not start with 40W. An empty code creates no work. Submission and reads make no directory requests. The worker resolves the stored code once per admitted attempt, and approval reuses that check.
- Each check, submit or restore runs once at a time. Submitting or restoring disables the form and Cancel. The wizard only navigates if it is still open when the request finishes.
- No idempotency key: a retried POST after a lost response fails with the duplicate-location error instead of duplicating.
- Location asks for the plant name and coordinates. On wide screens the name spans the form and both coordinates share the next row. Each Continue refreshes the recycle bin before offering a restore or checking the coordinates through the API. A failed bin read shows a location check failure. The wizard ignores a response if the coordinates changed. An unsupported point opens its Latitude error. A failed check can be tried again. A duplicate on final submit returns focus to Open existing plant with the declaration kept.
- Plant asks for mounting, panel capacity, grid export limit, production start, an optional distinct capacity start and EIC. Fixed mounting and a limit above capacity show guidance while the administrator can still send. The server supplies the default meter point. Both date limits are validated against the plant day on the server.
- The wizard keeps every step mounted (hidden) so one `FormData` spans all steps. It is read before the fieldset is disabled, because disabled controls drop out of `FormData`.

## Tests

- `tests/test_site_onboarding.py`: combined API, atomic rejection, 403 across tenants, query count of the site list, approval materializing the submission, duplicate coordinates, restore conflicts, concurrent site and plant submit (`Barrier`, operations only), purge. `tests/test_plant_parameters.py` (zones, names, one `region_created` event), `tests/test_onboarding_boundaries.py` and `tests/test_site_states.py` (blocked locations), `tests/test_admin_plant_console.py`: console add (redirect to the review page, field errors, duplicate location, decimal commas).
- `tests/test_plant_operations.py` (`test_invalid_configuration_is_atomic`, `test_tenant_and_binding_boundaries`), `tests/test_plant_commands.py` (`configure_plant` creation), `tests/test_domain_error_codes.py` (`test_site_input_errors_name_the_rejected_field`), `tests/test_workspace_authorization.py` (viewer 403 on `sites/` and `plants/` POST), `tests/test_security_audit.py` (CSRF refusal on `sites/`), `tests/test_api_localization.py` (error shape), `tests/test_route_policy.py` (roles per route), `tests/test_session_serialization.py` (429 `session_busy` on `sites/`).
- `web/tests/site-setup.spec.ts` (steps, refusal focus, pasted pairs and decimal commas, bin offer, open existing, single submit, blocked locations), `web/tests/site-forms-model.spec.ts` (pair and number rules, shared paste table `web/tests/support/coordinate-pastes.ts`), `web/tests/admin-workspace-submit.spec.ts` (console paste), `web/tests/plant-onboarding.spec.ts` (mocked API: add a plant through `sites/` then approval refresh, retry after error, complete setup); `web/tests/transport.spec.ts` (a change refused twice as busy is reported); `web/integration/workspace.spec.ts` (real backend, complete setup on an approved region, configuration revision 1).
- Gaps: no real-backend browser test of `POST sites/`; no test drives a tenant or region lock timeout or the `submission` throttle through `sites/`.
