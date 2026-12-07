# Plant capacity over time

A plant has one dated list of panel capacities in MWp and grid export limits in MW. The first
declaration requires both values and defaults the first capacity day to the declared production start.

## Entry points

- Settings > Capacity follows Technical details. Viewers and blocked administrators read the rows
  as text, and workspace administrators who can edit add a change or select a row marked with a
  chevron to correct it.
- Workspace reads include capacity in GET /api/tenants/{tenant}/sites/ and GET
  /api/tenants/{tenant}/regions/{region}/plants/. Site and plant creation declare the first row.
- POST /api/tenants/{tenant}/regions/{region}/plants/{plant}/capacity/ calls
  `pyracast.method_forecasts.capacity_save.save_capacity`, which composes the list change with the
  calibration and outage-scan follow-ups. Every `add`, `correct` or `delete` sends the seen
  `revision`. Correct and delete identify an `entry`. Add and correct send `first_day` and
  both capacities.
- The console's plant review at /admin/plants/{region}/ shows the list. Add plant at
  /admin/workspaces/{tenant}/plants/new/ declares the first row. Edit plant at
  /admin/plants/{region}/details/ can correct that row before first approval and lists later rows;
  `capacity_save.revise_pending_declaration` saves the declaration and that row together with the
  same follow-ups.
- `src/pyracast/plants/management/commands/configure_plant.py` accepts capacity options at
  creation. Those options are refused with `--plant-id`.

## Sequence

```mermaid
sequenceDiagram
    actor A as Workspace administrator
    participant API as Capacity API
    participant S as Save capacity
    participant DB as PostgreSQL
    A->>API: POST operation and seen revision
    API->>API: Check access, plant scope and input
    API->>S: Save one row change
    S->>DB: Begin, lock workspace, recheck membership, lock active region and plant
    S->>DB: Read latest and, if different, seen revision
    S->>S: Compare the target row (and the neighbours a delete or a move joins) and validate the resulting list
    alt Refused
        S-->>API: Roll back and return error
    else Identical retry or no change
        S-->>API: Current plant without writes
    else Changed
        S->>DB: Insert new revision and rows, record capacity change event
        S->>DB: Supersede open calibration runs and record completion events
        opt Values changed in processed outage history
            S->>DB: Retire the current meter's pending candidates and restart the scan at its history limit
        end
        S->>DB: Commit
        S-->>API: Current plant
    end
    API-->>A: 200 with plant and latest list, or error
```

## Data

| Table | R/W | What |
| --- | --- | --- |
| `auth_user`, `accounts_membership`, `accounts_tenant` | R | Active workspace membership is rechecked under the workspace lock. |
| `regions_region`, `plants_plant`, `plants_plantconfiguration`, `plants_plantsubmission` | R | Capacity saves lock the active region and plant. Reads include the time zone and technical declaration. |
| `plants_plantcapacity`, `plants_plantcapacityrow` | R/W | Read the seen and latest lists and allocate new entry IDs. Write a full list on each changed revision. |
| `plants_plantevent`, `plants_calibrationrun` | W, R/W | Record the capacity change and the runs it superseded. |
| `connections_sitebinding`, `metering_epiasconnection`, `metering_epiasconnectionrevision` | R | Installation date and connected meter bound the scan's history. |
| `incidents_outagedetectionscan`, `incidents_outagecandidate`, `incidents_outagecandidateevidence` | R/W | Queue the restart, retire pending candidates and return reviewed candidates' tracking to their evidence. |
| `plants_methodissue`, `method_forecasts_retrospectiverequest` | R/W | The forecast and retrospective flows record and read capacity pins. |
| `incidents_plantincident`, `incidents_incidentrevision` | R/W | The outage flow records and reads the declared panel capacity. |

## Authorization

- Active workspace members can read capacity. The capacity API requires the workspace
  administrator and rechecks the role while holding the workspace lock.
- A support visit reads capacity with the plant list (`sites/` GET) as the administrator; the
  capacity route refuses it like every change of a visit (`permission_denied`), so Settings
  shows the rows as plain text without Add or corrections.
- The platform administrator uses the MFA-gated console to read capacity, declare it on Add
  plant and correct the earliest row before first approval. After approval the console shows
  capacity read-only.
- Suspended plants can be read and refuse capacity saves. Trashed plants are outside the active
  region scope for reads and saves.

## Failure paths

| Condition | Result |
| --- | --- |
| Signed out, missing or stale CSRF token | `401 not_authenticated` or `403 csrf_failed`, respectively |
| No active workspace membership, or member without the administrator role tries to save | `403 membership_required` or `403 workspace_admin_required`, respectively |
| Region or plant missing, outside the requested scope or trashed | `404 not_found` |
| Unsupported method, malformed JSON | `405 method_not_allowed` or `400 bad_request`, respectively |
| Invalid input, unknown revision or entry, nonpositive or nonfinite capacity | `400 invalid_request` |
| Duplicate day, equal neighboring values, or no row in force today after the change | `400 invalid_request`. A duplicate day identifies the existing entry. |
| Suspended plant | `400 plant_edit_blocked` |
| Another save changed or deleted the targeted row; for a delete, changed, deleted or added a row directly before or after it; for a correction that moves its row away, made the two rows it stood between equal while the move was valid on the confirmed list (a move already invalid there keeps its field error) | `409 capacity_entry_changed` with the current plant as `current` (the shared plant conflict shape), unless the requested result already holds |
| Database lock timeout, deadlock or canceled query | `503 busy`, `503 database_conflict` or `503 request_timeout`, respectively |
| Console capacity form invalid or details form stale | HTTP 400 form page. A stale form uses `conflict`. |
| Console details page opened or submitted after the plant's first approval | HTTP 404. |
| Capacity changed since the console approval page opened | HTTP 400 review page with the `conflict` refusal message. |
| Cutover preflight fails | Migration raises `RuntimeError` with plant IDs and failed rules before schema changes. |

## Rules and invariants

- Every row starts on or after production start. Capacity saves and declaration edits take the same workspace, region and plant locks. A pending console correction validates the new production start and capacity list together.

- The row in force is the last start on or before the plant-local day. Before the first row
  there is no capacity. The API returns newest first with current, planned and past states.
  A past row ends the day before the next row begins.
- During inline editing, other rows remain readable as text and Add is hidden. Cancel returns
  focus to the selected row if it still exists, or to Add.
- Add defaults to the plant-local day and fills untouched fields from the displayed row in
  force on the selected day. Correction starts with the selected row's values. Date changes
  and polls preserve typed values, and polls preserve focus and field errors. An occupied day
  links to its correction and transfers only typed values.
- A correction or delete conflict refreshes the list and focuses the notice. If the row itself
  changed from any version the person saw (the correction's or a polled delete target), every
  field takes the server's value and any unanswered attempt is dropped; if the row was deleted,
  the form switches to Add with only the typed values; if only a nearby row changed, the notice
  says so and the typed day and values stay. Delete previews the preceding values or resulting
  gap of the list the correction shows and names any row merged with its neighbor; a poll that
  changes the row or a neighbor while the question is open shows the new result and confirms
  against that list, or shows the refusal when deletion is no longer allowed. A delete conflict
  says whether the row itself or a nearby row was edited and asks for confirmation again if
  deletion is still allowed.
- An operation uses the revision from when it was opened or confirmed. Send again repeats the
  original request body after a lost answer. Capacity and technical details each retain their
  newest revision across saves and polls. The portfolio and technical CSV use the current row.
- Each revision is immutable. Both values must be finite and positive. Start days are unique,
  adjacent pairs differ, and one row must be in force today. A stale save can preserve changes
  to other rows. Deleting between equal neighbors keeps the earlier neighbor.
- A request whose fields pass the serializer (a zero or missing value is a field error before
  any other check) is checked in one order (`capacity.apply`): the targeted entry (unknown, already as
  requested, changed since); a delete's neighbors as shown; for a move, the rows it leaves
  being equal now, a conflict only when the move was valid on the shown list; then on the
  latest list a row in force today, no row before the production start, positive values, a
  duplicate day, equal neighbors. A request
  invalid on the shown list therefore keeps a field error, and a move onto a taken day names
  the entry there even after another writer made other rows equal.
- Approval checks the capacity values shown during review. A live issue pins the newest list
  recorded by its slot. A retrospective request pins the list seen at request time, and recorded
  replay uses the issue's pin. History starts at the later of the first capacity day and the
  facts history start. Background forecasts use the list held at snapshot collection.
- Outage panel and export ceilings use the row in force at the plant-local start, falling back
  to the earliest row. The outage records the panel value, which scenario scaling uses as its
  denominator. Production plausibility uses the capacity in force on the observed day.
- Every changed save supersedes pending or running calibration runs. An effective change in
  processed outage history restarts the scan at its history limit, so the next scan gives what a
  fresh scan gives: every pending candidate of the current meter is retired and decided
  candidates stay.
- Before schema changes, `src/pyracast/plants/migrations/0017_plant_capacity.py` validates the
  latest dated list wherever facts exist. A configured plant requires facts, and any submission
  awaiting approval for it must match today's row. A current configuration whose pair differs
  from today's row is reported in the migration output (plant ID and both pairs) and enters no
  row: the dated list stays. An unconfigured plant requires a submission with both values. The
  cutover copies facts revisions, links existing issues and retrospective requests by their
  original facts revision, and preserves the panel value from each outage's declared
  configuration, so scenarios of issued days keep their figures.

## Tests

- `web/tests/plant-capacity.spec.ts` covers Settings edits and repeats an unanswered delete
  with the confirmed revision and entry after a newer poll.
- `tests/test_plant_capacity.py` covers access, validation, concurrent saves and immutable lists.
- `tests/test_site_onboarding.py` and `tests/test_admin_plant_console.py` cover declaration,
  pre-approval correction and stale approval.
- `tests/test_capacity_pins.py` and `tests/test_capacity_readers.py` cover forecast pins,
  retrospective replay, outage rechecks, calibration, background forecasts and production.
- `tests/test_capacity_migration.py` covers backfill and refusal before schema changes.
