# Report, edit, resolve and cancel plant outages

A workspace administrator records actual operating periods of a plant (cause, start, optional end, remaining DC, inverter and export capacity in MW) on the plant's Outages tab, edits them, resolves them with an end time, or cancels them as recorded in error. Every write adds an immutable revision for the outage scenario. Only changed excluded periods supersede open calibration work, and the calibration in use keeps its factor. Viewers propose changes through `change-request-submission`. A direct report goes through `create_incident`. Edits use `save_incident` and `finish_incident`, which also apply approved proposals after validation.

## Entry points

- `web/src/features/plant/outages.tsx` `Outages` (tab of `plant-workspace.tsx` `PlantWorkspace`, loaded on demand as in `plant-portfolio`) with `web/src/features/plant/outage/outage-editor.tsx` `OutageEditor`, `web/src/features/plant/outage/outage-card.tsx` `OutageCard` (inline resolve and cancel forms), `web/src/features/plant/outage/stale-changes.tsx` and `web/src/features/plant/outage/model.ts` `submitOutageChange` (`reduceOutages` holds the screen's one workflow). Role from `useCanManageWorkspace`; the viewer branch posts proposals instead. Each send carries a key: the outstanding attempt's key when the change repeats it, otherwise a new one; a create and a proposal send it.
- `GET`, `POST /api/tenants/{t}/regions/{r}/plants/{p}/outages/` -> `pyracast.incidents.api.IncidentsView` (list ordered `-starts_at`, `-id`, 50 per page, answered as `IncidentPage`: the page plus `can_propose` and `proposal_unavailable_reason` from `change_requests.policy.outage_proposal_refusal`, rows `IncidentListOutput` with the actor's own latest pending request as `pending_request_id`); the create takes an optional `idempotency_key` (UUID); `PUT .../outages/{i}/` -> `IncidentView` (full replacement); `POST .../{i}/resolve/` -> `ResolveView`; `POST .../{i}/cancel/` -> `CancelView`. Routed in `pyracast.plants.urls`; writes are admin routes and the list a member route of `ROUTE_POLICIES`.
- Operations `pyracast.incidents.operations.create_incident`, `save_incident` and `finish_incident` (the last two also called by `change_requests.operations.approve_request`); side effect `pyracast.plants.preparation.incidents_changed`. Actor: workspace administrator. No command, job or external call.
- `pyracast.incidents.evidence` (`select_incidents`, `pinned_incidents`) feeds the forecast and email outage scenario. Recorded outages label overlapping valid meter intervals `outage` for the Production tab, detection and calibration. Method training leaves out a meter hour only when an overlapping outage satisfies `incident_policy.limit_applies`. `plants/incident_policy.py` turns the revisions into the clipped, merged periods used for calibration evidence checks and fingerprints.

## Review a possible outage

- The Outages tab reads the plant's paginated `/outage-candidates/` list while the tab is visible. It pauses automatic candidate refreshes during a recorded-outage change, candidate review, or uncertain save. Manual retry remains available. It shows pending candidates and the latest evidence status. When the check has usable evidence and there are no pending candidates, the ordinary outage list is shown without a candidate panel. Incomplete data gets a specific explanation.
- Each candidate shows the estimated start and end, its priority and observation status, and measured and expected MWh over comparable intervals. The evidence details distinguish the last observation from the estimated outage end and give the production source. Real-time generation is marked provisional. The customer API and card omit the expected energy source and detector identifier. The source is recorded in the stored evidence and the operator's reference decision, and the detector identifier stays on the stored candidate.
- Any workspace member can read the evidence. An administrator can confirm a new outage, link a recorded outage, or reject the candidate with an optional reason. Confirmation uses the same fields and validation as a manual report, suggests a title that names the event (for example, "Short stop"), and defaults to type Other and an unknown capacity effect. The administrator can save the suggested details as they are. Unchanged suggested times retain their original instants. Link is offered only when an uncancelled record overlaps the observed period. If an open Link form loses its last option, it shows the no-overlap message and moves focus to Back to decisions. The API checks overlap with actual supporting intervals for both link and confirm.
- A decision sends `expected_revision` to `/outage-candidates/{candidate_id}/confirm/`, `/link/` or `/reject/`. A 409 carries the current candidate. If it is still pending, the form keeps its entries until the reviewer acknowledges the new evidence and submits again. If already decided, the old form cannot submit. A confirmed decision refreshes the candidate list and recorded outages.

## Production evidence

The outage worker scans active plants whose current configuration belongs to the region's
current approved revision. The configuration supplies the coordinates and time zone for
each scan, including at plants approved without a provider site. The worker uses one
verified generation reference for the configuration and EPİAŞ meter identity, when applicable.
The candidate sources are authorized
Solcast estimated actuals and DWD satellite radiation through the commercial Open-Meteo account.
Satellite timestamps mark the end of the preceding hour.
[Satellite Radiation API](https://open-meteo.com/en/docs/satellite-radiation-api).

The EPİAŞ meter identity is the first revision of the connection's meter period (see
[Production collection](epias-collection.md)), so a reconnect to the same meter keeps the scan's
cursor, candidates and reference decision; a replacement meter's history starts at its first
full day. A scan claimed before a reconnect or disconnect is not published after it. While the
meter is disconnected no scan runs; a rescan or capacity correction in that gap keeps the meter
and its replacement floor, and a reference recorded for no meter switches the scan to no meter.
The scan measures at one instant read under the plant lock and does not pass a day whose
readings have not arrived while a collection job of the meter period is open for it; readings
a recorded outage or a manual mark excludes, and an hour a manual reading covers, count as
arrived. Re-recording an identical reference switches the scan to that reference's scope.

A scope without a reference decision reports `reference_unverified`. A gap in the selected
reference reports `missing_reference` when meter evidence is available. It leaves those hours
unassessed, including dates before the selected reference's archive. A decision for a different
source restarts the scan at its history limit, retires every pending candidate of the current
meter and invalidates any outstanding lease. Reviewed candidates keep their decisions and the
earlier source in their stored evidence. Same-source verification keeps its cursor and fitted
reference when the measurement scope still matches.

While the current configuration's scan reports `reference_unverified` and measured production a
benchmark could use exists, the delivery health check counts the plant under
`steps_waiting_for_platform_admin` ("Record the outage reference", linked to the plant page) and
the platform administrator receives the steps-waiting alert. `reference_evidence_exists` reads the
measured hours from the floor `record_outage_reference` uses (capacity history, installation date
and a replacement meter's first full day, not the configuration's creation) to the start of the
plant's day, keeps valid hours and applies the benchmark's coverage rule (`coverage_suffices`: at
least 48 hours in three UTC ISO weeks with energy above zero). A forecast-only plant, a short new
meter or only zero or invalid readings raise nothing. Recording the reference resets the scan and
the step clears at the next check. No console action records it: the host command below is the
way ([runbook](../DEPLOYMENT.md#alert-events)).

Use `pyracast select_outage_reference --plant-id ID --configuration-id ID --benchmark FILE`, with
`--meter-identity-id ID` for a verified EPİAŞ measurement identity (the meter period's first
revision, also each input series' `scope` below). This privileged command records
a benchmark decision and its evidence digest. The JSON report supplies `benchmark_id`,
`scope_sha256`, `evidence_sha256`, offset-aware `fit_through`, `holdout_start`, `holdout_end`, and
`weekly` rows.
Each row supplies one UTC ISO Monday `starts_on`, paired `hours`, total `actual_mwh`, and the
`solcast_absolute`, `solcast_signed`, `satellite_absolute`, and `satellite_signed` error totals
in MWh. Calculate errors as reference minus measured for the same fully observed UTC hours after
the fit has ended. Use matching production basis, independent reference estimates and documented
operating conditions. The report contains aggregate energy and error totals.
Compute the SHA-256 over the entire report with `evidence_sha256` removed. Serialize it as UTF-8
JSON with sorted keys, ASCII escapes, and no spaces between separators, then insert the lowercase
hex digest. Use the same serialization for `scope_sha256` over an object with the integer
`plant_id` and `configuration_id`, plus `meter_identity_id` as an integer or JSON null.
The scope digest protects against selecting the wrong report during operations.

`pyracast build_outage_reference_benchmark` reads hourly JSON from standard input and writes the
aggregate report to standard output. Pipe the output of the authorized measurement export into
this command and save only the report for `select_outage_reference`. The input object supplies
`benchmark_id`, `fit_through`, `holdout_start`, `holdout_end`, and three independently scoped
series named `measured`, `solcast` and `satellite`. Each series supplies a `scope` object with
`plant_id`, `configuration_id`, and `meter_identity_id`, plus an `hours` array. A reference row
has the shape `{"start":"2026-10-04T09:00:00Z","end":"2026-10-04T10:00:00Z","mwh":1.2}`.
Each measured row also requires a boolean `eligible`. Apply one physical daylight, clipping and
operating-condition policy to both sources using this flag, before examining prediction errors.
Supply independently fitted reference estimates in MWh on the same production basis as the meter.
The command joins complete UTC hours by interval, omits absent, null and ineligible hours from
both scores, and rejects duplicate intervals, scope mismatches and samples outside the holdout.
A measured zero is an observation. Only weekly sums, benchmark metadata and digests leave the
command. It uses the same acceptance checks as the recording command.

The command derives hourly MAE and mean bias from pooled errors and paired hours. WAPE divides
total absolute error by the same measured energy for both sources. The lower-MAE source must also
win at least two-thirds of the included weeks. The automatic decision requires at least 48 paired
hours across three distinct weeks. These minimums define evidence accepted by the automation.
An inconclusive report leaves the existing decision history intact.

The initial scan can cover 400 days, in batches of at most 11 plant-local days. The first verified
meter can contribute authorized historical readings. A replacement meter revision starts on the
first full local day covered by that revision. A replacement's benchmark holdout must start and
its fit must end on or after that boundary. The worker checks recent data every two hours.
Two consecutive deep shortfalls in strong sunlight, including a near-zero
production hour, can open a short-stop candidate. A persistent loss needs at least seven
comparable days with a deficit greater than 15% within fourteen calendar days. A borderline
reading keeps the earlier low days in that window. A comparable day at or above 93% of expected
energy resets onset. Three supported healthy days within seven calendar days confirm recovery.
A comparable day below that recovery threshold restarts the recovery check.

The first stable operating reference describes the production visible during onboarding. An
existing loss can look normal until a credible higher operating level is observed. A reference
can rise after fourteen stable, supported days within twenty-one calendar days at least 15%
above the current reference. A sustained loss keeps its reference fixed through recovery.
The persistent test excludes intervals at or near the configured AC ceiling and those flagged
as clipped by the reference. It can miss changes visible only at the export ceiling and small
inverter losses below its threshold. Both reference fitting and recovery require unclipped
observations.

A gap in usable observations leaves the end unconfirmed. A sustained candidate's measured and
expected totals cover the latest seven supported low days, which may be separated by gaps.
The displayed comparison dates and matched hours identify which observations the totals use.
The comparison guidance appears for workspace readers who can record or propose outages.
Reviewers can use inverter telemetry, work orders, snow observations and grid restrictions to
establish the cause and dates.

After a targeted correction to older meter or reference data, a platform administrator can queue
one approved plant again with
`pyracast rescan_outages --username USER --plant-id ID --reason TEXT`. The rescan is recorded as a
plant event with the operator, the first day and the reason. The operator's platform role is
checked again on the locked account row before the plant is locked. It is refused when the plant
has no completed day to check. A running delivery loses its publication claim. It may finish reading, but
the new scan owns publication.

Every restart (a rescan, a capacity correction in processed history or a decision for another
reference source) replays from the history limit with nothing kept, so the result equals a fresh
scan over the same data. Every pending candidate of the current technical details and meter is
retired: it leaves the Outages tab and is never matched again; candidates of an earlier meter stay
listed. A reproduced finding is a new candidate. Reviewed candidates and recorded outages stay;
their tracking returns to the reviewed evidence. Earlier comparison versions keep what was known
before the restart. Until the replay reaches yesterday the list says past days are being checked,
fills again day by day and takes no decision. A weather read that fails for a passing reason is
retried after the recheck interval, never passed over. Restarts use the same bounded background
batches as the initial scan.

## Scheduled forecast comparison

The dispatcher's outage phase reserves an evaluation for recent completed dates with a paid,
issued day-ahead forecast and pending candidate evidence published before its forecast reference
time. Both admission and replay use the forecast's technical details, the meter attached at that
time and the reference source selected by then. A retired candidate counts only for forecasts
whose reference time is not after its retirement. Earlier evidence can still qualify before a source
decision is recorded if its meter scope is known. It considers delivery dates two through eight
UTC calendar days back and stores one evaluation per plant and date. Reservation and execution
leases live in PostgreSQL on the
`OutageShadowSample` row. The `evaluate_outage_shadow` actor runs on the `outages` queue, retries
failed attempts after a back-off and publishes only while its lease still holds for an active plant.

The stored result records the comparison and the observed production available at evaluation time.
It counts paired hours with provisional production separately. The operator can run
`evaluate_outage_shadow` again for revised data, using the read-only scoring flow in
[method-issues](method-issues.md).

## Sequence

```mermaid
sequenceDiagram
    actor A as Administrator
    participant UI as Outages tab
    participant V as Outage views
    participant Op as Incident operations
    participant DB as PostgreSQL
    A->>UI: "Report, edit, resolve or cancel"
    alt "future or nonexistent local time, end not after start, no start, no capacity"
        UI-->>A: "Inline error, no request"
    else form valid
        UI->>V: "POST or PUT with X-CSRFToken (expected_revision except create)"
        alt "no session or bad CSRF"
            V-->>UI: "401 not_authenticated or 403 csrf_failed"
        else "non-member or viewer"
            V-->>UI: "403 membership_required or workspace_admin_required"
        else "unknown location or plant"
            V-->>UI: "404 not_found"
        else "invalid body"
            V-->>UI: "400 invalid_request"
        else "authorized and valid"
            V->>Op: "create_incident, save_incident or finish_incident"
            Op->>DB: "BEGIN, lock tenant, check admin, lock region, plant, incident row"
            alt "create whose key this person already used on this plant"
                Op-->>V: "same values: the stored outage, nothing written; other values: raise"
                V-->>UI: "201 with the stored outage, or 409 idempotency_key_reused"
            else "admin revoked, unknown incident, stale revision, rule violation or lock wait over 5 s"
                Op-->>V: "raise, rollback"
                V-->>UI: "403, 404 not_found, 409 incident_revision_changed with current, 400 incident_* or configuration_unavailable, 503 busy"
            else checks pass
                Op->>DB: "save incident, insert IncidentRevision snapshot"
                Op->>DB: "If the period changed, supersede affected open runs and mark preparation due"
                Op->>DB: COMMIT
                Op->>DB: "after commit: one preparation attempt may insert a pending run"
                V-->>UI: "201 or 200 IncidentOutput, list reloads all pages"
            end
        end
    end
```

## Data

| Table | R/W | What |
| --- | --- | --- |
| `incidents_plantincident` | R/W | Current state: kind, title, notes, `starts_at`, `ends_at` (null = active), three capacities, `cancelled_at`, `revision`, `declared_configuration_id`, `declared_dc_mw`, the create's `idempotency_key` |
| `incidents_incidentrevision` | R/W | One snapshot per revision. `created_at` is the knowledge time for `as_of`. Calibration checks compare excluded periods from pinned and current revisions. |
| `accounts_tenant`, `accounts_membership`, `regions_region`, `plants_plant` | R (`FOR UPDATE` on tenant, region, plant); R | Locked in that order by `authorize_change` and `lock_incident_plant`; member check by the route policy, administrator check in the policy and again in the operation |
| `plants_plantconfiguration`, `plants_plantcapacity`, `plants_plantcapacityrow` | R | Technical details supply the inverter ceiling. The capacity row in force at the outage's local start supplies panel capacity and the export ceiling. |
| `change_requests_changerequest`, `change_requests_incidentchange` | R | The actor's own pending requests on the outages a list or a stale-write conflict returns; the proposal flag counts the member's pending requests on the plant, production requests included |
| `plants_calibrationrun`, `plants_plantevent` | R/W | Pending or running runs superseded, one `calibration_completed` event each; after commit a preparation attempt may insert a pending run with a `calibration_scheduled` event |
| `plants_plant` | W | `calibration_preparation_due_at`: the durable request for preparation |
| `plants_productionobservation`, `metering_epiasconnection`, `metering_epiassnapshot`, `forecasts_forecastsnapshot`, `plants_calibrationactivation`, provider binding | R | After commit, in its own transaction: `prepare_calibration` reads these to decide whether a run is needed |

## Authorization

A [support visit](support-visit.md) sees outages and candidate evidence as the administrator does and records, edits and reviews them while its editing is on.

- Route policy: `RoutePolicy` (`pyracast.api.permissions`) runs before validation: writes admit only active administrators of `tenant_id`, so a viewer gets 403 `workspace_admin_required` even for an invalid body; reads admit any member (`membership_required` otherwise). `SessionAuthentication` enforces CSRF on writes (403 `csrf_failed`). Region and plant must belong to the tenant and the region must not be trashed (`ScopedView.plant_queryset`).
- Operation: `authorize_change(role=admin)` re-checks under `FOR UPDATE` on the tenant (serializes with administrator reassignment). The incident is fetched with `plant=plant`, so an id from another plant or tenant is a 404.
- Database backstops: exclusion constraint `plantincident_plant_interval_excl` (per plant, uncancelled rows), checks `plantincident_ends_at_chk`, `plantincident_kind_chk` and `plantincident_available_*_mw_chk`, unique `incidentrevision_incident_revision_uniq` and `plantincident_idempotency_key_uniq` (plant, author, key), deferred composite FK `plantincident_declared_configuration_plant_fk` (declared configuration belongs to the same plant).

## Failure paths

| Condition | Result |
| --- | --- |
| No session | 401 `not_authenticated` with `WWW-Authenticate: Session` |
| Bad CSRF | 403 `csrf_failed` |
| Viewer write; non-member | 403 `workspace_admin_required`, `membership_required` (also for an administrator role revoked before the operation's tenant lock) |
| Unknown or trashed location or plant; unknown incident id for the plant | 404 `not_found` (also when trashed after the view check) |
| Unknown field | 400 `invalid_request`, reason in `message` without `fields` |
| Naive timestamp, bad kind, negative or non-finite capacity, blank or long title, long notes, missing or non-positive `expected_revision`, missing resolve `ends_at` | 400 `invalid_request` with `fields` |
| Start in the future; end not after start; end after now; capacity above the ceiling in force when the outage started; overlap; edit of a cancelled outage, resolve of a resolved or cancelled one, cancel of a cancelled one; no current configuration to report or reopen against | 400 `incident_starts_in_future`, `incident_ends_before_start`, `incident_ends_in_future`, `incident_capacity_exceeded`, `incident_overlap`, `incident_closed`, `configuration_unavailable` |
| Create with a key this person already used on this plant, with values other than its first revision's | 409 `idempotency_key_reused` (generic `Error` body); nothing written |
| `expected_revision` differs (checked before the closed checks) | 409 `incident_revision_changed` with the stored outage as `current`, as the actor's list row (`IncidentListOutput`) |
| Lock wait over 5 s (`lock_timeout`); deadlock | 503 `busy`; 503 `database_conflict`; both with `Retry-After: 1` |
| Statement over 60 s | 503 `request_timeout` with `request_id` |
| Database constraint violation | Unmapped, 500 `server_error` with `request_id` |
| UI: future time, nonexistent local time (DST gap), end not after start, no start, reduced capacity without a value | Inline form error, no request |
| UI: stale edit, resolution or cancellation | The form keeps what was typed, lists what changed and saves only on a second explicit save, or discards; the list reloads |
| UI: a write whose answer was lost (`UnconfirmedError`: no answer, an unreadable 2xx, a bare gateway status or the maintenance refusal) | The form stays open with the "Change not confirmed" notice and the list is read again; while the input equals the attempt the notice says that sending it again saves it once, and that send reuses the attempt's key and revision. A repeat of the outstanding attempt that is a direct edit of the same outage, answered 409 with a `current` that is the next revision, not cancelled and holding every value sent (times as instants), closes as saved after a list reload, sending nothing more |
| UI: the list read fails while an attempt is outstanding | The general "Change not confirmed" notice stays beside the read failure |

## Capacity and outage history

An outage revision keeps its declared panel capacity. Every create and edit, also one that changes only the notes, records the panel capacity in force on the start day, so it rescales the reported panels when that value differs from the previous revision's. An outage that starts before the capacity list uses its first row. Scans pin the list when they claim work and use the values for each day. A [capacity change](plant-capacity.md) affecting processed days queues a bounded recheck while keeping decided candidates.

## Rules and invariants

- Satellite requests for fixed panels use horizontal geometry, with tilt and azimuth both set to zero. The scan starts no earlier than the first capacity row, which is bounded by production start.

- [Shadow issues](method-issues.md) freeze the outage revisions known at the update slot and
  apply them to the method's capped median steps. A record without figures reports unknown
  impact. Power is missing during
  the affected intervals, and the scenario has an incomplete day with no energy total. Method
  training leaves out a valid whole meter hour only if at least one overlapping recorded outage
  states a remaining capacity, including zero.

- Lock order is Tenant, Region, Plant, incident row. The plant lock makes the application overlap check race-free; the exclusion constraint is only the backstop.
- Intervals are half-open and touching periods are allowed. An open period overlaps everything that ends after its start, so one active outage blocks any new open one. Simultaneous faults share one period (`multiple`). Times must be aware, start not in the future, end no later than the server clock. A null capacity means unknown, never zero. `PUT` replaces all fields: omitted optional fields fall back to defaults (null capacities, empty notes, null `ends_at`).
- Outage forms show the plant's local time. The default report start and resolution end are set to the start of the current minute. The report, edit and end forms also keep the original instant for an unchanged time. An edited time uses the first occurrence of a repeated hour and is refused if the plant zone skips it. Both roles need a current plant configuration to report an outage, and "reduced" capacity needs at least one value. The form shows panel and export ceilings from the capacity row in force on the reported local start day, including when editing a resolved outage declared under an older configuration. When an inverter capacity is recorded, the form shows its ceiling for reports, open outages and resolved outages declared under the current configuration. The form has no ceilings without a current configuration. The server validates the dated panel and export ceilings and uses the declared configuration's inverter limit for a resolved outage. The status tag shows a translated label, with a warning tone for an active outage, and cancelled entries are collapsed.
- A write whose `ends_at` is null (a new outage, or an edit that leaves or reopens one open) is declared and validated against the current plant configuration. An edit with an end keeps the declared configuration, as do resolve and cancel. Scenarios scale reported panel availability by the target day's panel capacity divided by `declared_dc_mw`. The grid export cap follows the target day's row. For a background issuance, only a change to inverter capacity or the meter point invalidates the declared configuration and sets `unknown_outage_impact` and `outage_configuration_changed`. An export constraint in an AC generation issuance sets `export_constraint_not_applied_to_ac_generation`.
- A member's outage controls follow the list: the new-outage button and its explanation follow `can_propose` and `proposal_unavailable_reason` (`outage_proposal_refusal`); the administrator's follow the configuration. An outage holding the member's own pending request shows "Waiting for approval · View" in place of change, resolution and cancellation; at `pending_request_limit` every card hides them and the explanation names them. A card offers no proposal while an editor is open on its outage. An open editor whose outage disappears or is cancelled (for a resolution: is no longer active), or, for a member, whose outage comes to hold the member's own pending request or whose member reaches the limit, cannot send, says so and stays held until it is closed. The "Sent" notice clears on the next action.
- `select_incidents` takes, per incident, the newest revision with `created_at` at or before `known_at` and drops cancelled ones, so an `as_of` before a cancellation still sees the outage. `pinned_incidents` replays exact revision ids.
- A keyed create is answered once per plant, author and key: a repeat with the values of the first revision answers 201 with the stored outage in its current state (also after an edit, resolution or cancellation) and writes nothing. The workspace and plant locks serialize the key lookup and the create, so concurrent repeats see the first; `plantincident_idempotency_key_uniq` is the database backstop. Without a key every create is new.
- The screen keeps one outstanding attempt, set only by an unconfirmed answer and kept through a 429; an answer to that request other than 429 ends it, an answer to other content leaves it. An attempt is named by its content apart from the revision (texts trimmed as the server trims them), the viewer's access and the configuration the server validates it against (the plant's current one for a creation or an open edit, the declared one for an edit with an end, none for a resolution or cancellation). The forms offer the repeatable text only while their change equals it; a role, time zone, configuration or value change gives the general text and a new request. A proposal shows the receipt of the status it was answered with; a direct write shows none.
- Leave guard (`frontend-data-layer`): a repeat after a lost answer stops asking once it is confirmed, by its own answer or by the conflict that shows the lost change applied, before the list is read again (`web/src/features/plant/outage/model.ts` `answered`: phase `saved` without an attempt); an outage form shown again while the screen reads after a confirmed save does not ask (`OutageControls.pending`).
- A write whose outage period changed calls `incidents_changed`. Open runs whose excluded periods changed within their windows become `superseded`, lose their leases and record a `calibration_completed` event with reason `outage_history_changed`. The plant is marked due and one preparation attempt runs after commit. An ending beyond the calibration window leaves the window's evidence equal. The dispatcher retries failed preparation attempts through `prepare_requested_calibrations` when no run is open.
- The scenario applies while an outage is active at `known_at` or once the target day is complete. Customer forecasts use the issued steps for current outages and the issue's frozen scenario for past days. Archive preparation uses the issuance's single forecast snapshot and keeps its calibration factor, ID and recorded `model_version`. If the calibration's excluded periods change, both prepared results carry `calibration_evidence_changed`.

## Tests

- `web/tests/outage-candidates.spec.ts` covers confirmation, linking, stale decisions, the empty and missing-data states, and evidence accessibility on wide and narrow screens.
- `tests/test_outage_create_keys.py` (idempotency, scoping and concurrent creates), `tests/test_incidents.py` (API lifecycle, revisions and `as_of`, validation, overlap, concurrent create, reconfirmation, restore and purge), `tests/test_outage_stale_edit.py` (revision conflicts on direct writes and proposals).
- `tests/test_incident_policy.py` (clipping, merging and time offsets), `tests/test_incident_calibration.py` (supersede, preparation, replay and both lock orders), `tests/test_outage_evidence.py` (declared configuration, scoping, lock timeout and retained factors in live outlooks, saved reports and issuances), `tests/test_forecast_read_locks.py` (the reader keeps its snapshot while an outage is saved, and the next read adds the scenario with the same factor), `tests/test_calibration_requests.py` (durable preparation requests), `tests/test_operating_limits.py` (scenario arithmetic).
- `tests/test_timeseries_integrity.py` (cross-tenant configuration FK), `tests/test_route_policy.py` and `tests/test_workspace_authorization.py` (roles), `tests/test_error_contract.py` (incident codes), `tests/test_own_pending_markers.py` and `tests/test_outage_proposal_clarity.py` (proposal flags and conflicts), `web/tests/outages.spec.ts`, `web/tests/outage-screen-model.spec.ts`, `web/tests/unconfirmed-writes.spec.ts`, `web/tests/format.spec.ts`, `web/tests/change-requests.spec.ts` (mocked screens), `web/integration/workspace.spec.ts` (one real create).
- Gaps: the exclusion, check and unique constraints are never violated directly (only `plantincident_declared_configuration_plant_fk` is); the inline DST error of the form has no browser test.
