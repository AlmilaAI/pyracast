# Edit a plant's name and technical configuration

Panel capacity and grid export limit are recorded in [the dated capacity list](plant-capacity.md). The list has its own revisions. A workspace administrator saves the plant name, production start, mounting, EIC, inverter capacity and meter point from the Settings tab (or the `configure_plant` command). A platform administrator can correct a plant's name, declaration, first capacity row and coordinates from the console before its first approval. Both entry points write one typed `PlantParameters` (`plants/parameters.py`). A new, non-blank EIC must also pass the code's own rule (`eic.check_eic`: characters, length, shape and last character) in `save_locked_plant_parameters`, before any lookup is locked; a blank or unchanged code is never checked again, so a stored code never blocks a save. Before the first approval the console offers the platform administrator the box "This code is exactly as registered with EPİAŞ" for a new code whose last character alone fails; it waives nothing else, and the `submission_saved` event records `eic_confirmed_as_registered`. On a console save, the locked plant version is checked before the submitted fields are validated. One server rule (`operations.plant_edit_block`) refuses edits while the plant is suspended. While the region is pending or rejected the save records the declaration in the plant's `PlantSubmission` for activation at approval. An approved plant saves its values with the current approved location and optional binding. A save at the same location with the same values writes nothing. A name-only change renames the plant and its region. A change to technical details or the approved location appends an immutable `PlantConfiguration` revision, switches the plant to it, preserves the automatic calibration schedule, supersedes unfinished calibration runs and inserts fresh history jobs for a connected EPİAŞ plant. Every change advances `Plant.parameters_revision`, and a change made from an older revision is refused. Viewers and blocked administrators see the recorded facts as text. Empty EIC and inverter values are omitted.

## Entry points

- `PlantConfiguration` in `web/src/features/plant/workspace/settings-section.tsx` renders Technical details above Capacity and the plant CSV download. It displays an approval notice when the declaration is missing. The edit form sends `PlantRevisionInput` with `expected_revision` through `ActionForm` and `api.put`. The draft and conflict handling live in `parameters-draft.ts` and `parameter-conflict.tsx`. The onboarding form shares the mounting and EIC controls. The EIC field checks a new code with the same rule (`web/src/features/portfolio/eic.ts`) when it is left or a send is tried and sends nothing while the code is refused.
- `PUT /api/tenants/{t}/regions/{r}/plants/{p}/` -> `src/pyracast/plants/api.py` `PlantView.put` (`PlantRevisionInput`) -> `operations.revise_plant`. The route answers only `PUT`.
- Console: `GET|POST /admin/plants/{region}/details/` -> `src/pyracast/platform_admin/plants.py` `plant_details_page` -> `save_plant_details`, which calls `revise_pending_declaration` under a version check of the shown details and, for a changed location, `correct_location` (`location-change`).
- Command `configure_plant`: `create_plant`, or `revise_plant_outcome` with `--plant-id` and an optional `--expected-revision`; actor is `--username`. Approval (`activate_submitted_plants`) reuses `_save_configuration`, see `plant-approval`.

## Production connection and collection

- A revised declaration keeps the existing directory check while the normalized EIC remains the same. The transaction moves the check to the final parameter revision and preserves its observed evidence, due time, attempts and automatic lease. Any queued operator choice needs confirmation for the new revision.
- Replacing or clearing an EIC retires its lookup and cancels its work. Returning to an earlier code starts a new check. The transaction disables an enabled connection before it can schedule the new configuration's first batch when the edit clears a declared code or declares a different code from the connected feed. A blank declaration and a correction from blank to the connected code keep that identity and its plan mapping.
- Activating a new configuration supersedes its predecessor's pending and delayed collection jobs. Workers check the configuration again before claiming or publishing, and retained readings keep their original configuration. The current connected feed receives a fresh [production range](epias-collection.md) for the new configuration.

## Sequence

```mermaid
sequenceDiagram
    actor A as Admin
    participant UI as TechnicalDetails
    participant V as PlantView.put
    participant O as revise_plant
    participant DB as PostgreSQL
    A->>UI: Save configuration
    UI->>V: "PUT plant URL, values and expected_revision, X-CSRFToken"
    alt not signed in, not an active tenant admin, or CSRF missing
        V-->>UI: "401 not_authenticated, or 403 membership_required, workspace_admin_required, csrf_failed"
    else region or plant missing, trashed or foreign
        V-->>UI: "404 not_found"
    else PlantRevisionInput or PlantParameters invalid
        V-->>UI: "400 invalid_request, fields"
    end
    V->>O: "PlantParameters, expected_revision"
    O->>DB: "BEGIN, lock tenant, region, plant"
    alt suspended
        O-->>V: "DomainError plant_edit_blocked"
        V-->>UI: "400 plant_edit_blocked, reason"
    else lock wait over 5 s
        V-->>UI: "503 busy, Retry-After 1"
    else values and location revision equal the declaration
        O-->>V: "Plant, nothing written"
    else changed and expected_revision is not the plant's revision
        O-->>V: StaleParametersError
        V-->>UI: "409 plant_parameters_changed, current PlantOutput"
    else region pending or rejected
        O->>DB: "rename when the name differs; upsert PlantSubmission (base = current configuration), event submission_saved"
    else name only
        O->>DB: "plant_renamed, and region_renamed when the region name differs"
    else declared values or location revision changed
        O->>DB: "rename, insert revision n+1, repoint plant, supersede runs"
        O->>DB: "event configuration_created, EpiasCollectionJob rows if connected"
    end
    O->>DB: "parameters_revision + 1 when a value or the name changed"
    V-->>UI: "200 PlantOutput"
    UI->>UI: "reload the draft from the saved plant"
```

## Data

| Table | R/W | What |
| --- | --- | --- |
| `accounts_tenant`, `accounts_membership`, `regions_region` | R | Tenant then region locked; membership read by the route policy and `authorize_change`; region status controls suspension and the approved revision controls configuration currency |
| `plants_plant` | R/W | Locked; `name`, `parameters_revision` and `current_configuration` |
| `plants_plantsubmission` | W | Upserted while the region is pending or rejected, with `base_configuration` = the configuration current then; it is the declaration while that base is still current (`parameters.declaration`) |
| `plants_plantconfiguration`, `plants_plantevent`, `plants_calibrationrun` | R/W, W, W | Each new row stores the approved region revision, latitude, longitude, time zone and optional site. The configuration revision increments by one. events `submission_saved`, `configuration_created`, `plant_renamed` (old and new name); `pending` and `running` runs become `superseded` (reason `configuration_changed`) with one `calibration_completed` event each |
| `metering_epiasconnection`, `metering_epiascollectionjob` | R, W | Enabled connection: 90 realtime jobs and, with a settlement plant, 12 settlement months for the new configuration; rows only, dispatched later |
| `regions_region`, `regions_auditevent` | W | A new plant name also renames the region: `region_renamed` |

## Authorization

Viewers and administrators of a blocked plant see the recorded technical details as a description
list. A missing EIC code or inverter capacity reads "Not set".

- DRF: `RoutePolicy` (`api/permissions.py`, `ROUTE_POLICIES`) lists the plant route as `PUT` admin only; it refuses before the view runs and session authentication enforces CSRF.
- View: `ScopedView.plant_queryset` requires a live region and plant of that tenant (404).
- Operation: `authorize_change` repeats the administrator check under the tenant lock; the only check for the command. The console passes `Platform(user)` and requires a platform administrator instead. UI: `ActionForm` disables the fieldset and hides Save without `useCanManageWorkspace` or while `Site.edit_blocked_reason` is set (cosmetic). Database: check constraints on capacities and mounting; unique `(plant, revision)`.

## Failure paths

| Condition | Result |
| --- | --- |
| Anonymous | 401 `not_authenticated`, `WWW-Authenticate: Session` |
| Not a tenant member, a viewer, an inactive member | 403 `membership_required` / `workspace_admin_required` |
| Missing CSRF token | 403 `csrf_failed` |
| Region or plant absent, trashed or of another tenant | 404 `not_found` (also when trashed between the view check and the lock) |
| Unknown field, missing `expected_revision` or below 1, missing, blank or over-long name, a name with a NUL character, invalid inverter capacity, meter point, mounting, EIC or production date | 400 `invalid_request` with `fields` (`message` alone for an unknown field) |
| Suspended region | 400 `plant_edit_blocked`, the reason's sentence (`EDIT_BLOCK_MESSAGES`); the console shows an operator sentence (`CONSOLE_MESSAGES`) |
| A change saved from another `parameters_revision` | 409 `plant_parameters_changed`, `current` is the plant (`api.errors.current_on_conflict`); the form keeps every edit, lists the fields changed on the server with earlier and current value, keeps a value both sides changed with the server value beside it |
| Lock wait over 5 s (`lock_timeout`) | 503 `busy`, `Retry-After: 1` |
| Console: the shown details, revision or review status changed | Refused with a reload link; nothing saved |
| Console: location, workspace or plant gone or trashed, or the plant has been approved before | 404 |
| Command: invalid value, blocked edit or stale `--expected-revision` | `CommandError` with the validation messages; unknown user, region, plant or access gives one generic message; `--expected-revision` without `--plant-id` or below 1 is refused before anything is read |

## Rules and invariants

- Lock order is tenant, region, plant; Meter writers share the region and plant locks before taking the EIC and connection locks. The console details save takes the same locks before its version check, and its version covers the region revision, the review status and the shown values, so a form opened before an approval is refused.
- `PUT` replaces the declared fields in this form. Settings always sends EIC, including an empty value when cleared. The API defaults omitted inverter capacity to null and the meter point to `net_export`. Numbers are compared as floats with negative zero normalized to zero (`parameters.without_negative_zero`).
- `expected_revision` applies only to a change: an unchanged save from an older revision succeeds and writes nothing. `parameters_revision` advances with every change of the name or a declared value; a location revision change alone appends a configuration and keeps the parameters revision. The command overwrites without `--expected-revision` and prints the parameters revision it started from under the plant lock and the one it saved, or "unchanged".
- On the configuration branch a revision is made only when a declared value or the approved location revision differs; a name-only save keeps the configuration, calibration, automation and EPİAŞ jobs. A revision starts uncalibrated because activations are per configuration (`forecasting.calibration_at`). A plant rename (`_rename`, on both branches) also renames the region unless it already has that name.
- A plant in review records every technical edit in its submission, also when it was approved before; the submission awaits approval while its `base_configuration` is the plant's current configuration, and `PlantOutput.parameters` shows it, else the current configuration.
- Open calibration runs are superseded. Earlier activations keep their configuration. The revision transaction supersedes pending and delayed meter jobs from the previous configuration. Claims and publication recheck the configuration for running or redelivered work.
- Validation exists in `PlantInput`, `PlantParameters` (the command and the console reach it too), the constraints and the browser; `PlantParameters` is authoritative and names the refused field. Production start cannot be later than the plant-local day or the earliest capacity row. A joint console edit validates the resulting dates under the existing region and plant locks. Tracking mounting changes the transfer (`plants/transfer.py`). Satellite outage references use horizontal geometry for fixed panels.
- The console locks and checks the platform administrator before taking workspace locks on a details save. The declaration API reports field refusals under `fields` with the shared `invalid_request` message. It uses the same [EIC normalization rule as site onboarding](site-onboarding.md).

Technical details validate production start against plant-local today. A blank inverter capacity clears the stored value through explicit null. The form rejects malformed text before sending. The independent Capacity panel lists effective dates and the two recorded values, with add, correct and delete operations for administrators. See [Dated plant capacity](plant-capacity.md).

## Tests

- `tests/test_plant_parameters.py` (typed values, stale, concurrent and unchanged saves, edits during review, command revisions), `test_site_states.py` (edit blocks), `test_plant_operations.py` (revision history, declared facts, boundaries, identical and name-only saves, submission saves), `test_plant_api.py` (declaration validation, CSRF), `test_admin_plant_console.py` (preapproval console details, stale forms and refused approved-plant edits), `test_plant_commands.py`, `test_site_onboarding.py`, `test_workspace_authorization.py`, `test_calibration_automation.py`, `test_metering_history_backfill.py`, `test_plant_parameters_migration.py`.
- Playwright (mocked API) in `web/tests`: `plant-parameters-draft-model.spec.ts` (conflict draft), `workspace.spec.ts`, `workspace-roles.spec.ts`, `regions.spec.ts`, `plant-onboarding.spec.ts`.
