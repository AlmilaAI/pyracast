# Approve, reject or suspend a plant

A platform administrator (active staff superuser with verified MFA) reviews a submitted plant in the operator console and decides on its `Region`. Approval activates exactly the declaration shown on the review page and records the approved location and moment on the region. A current provider site must pass its existing validation checks. Approval of that site also inserts the first provider forecast job for the dispatcher. Reject and suspend need a customer-facing reason and change only the status. Each decision mails the workspace administrators; a rejected plant's administrator can correct it and resubmit it.

Both Approve controls show a paid weather estimate when the reviewed declaration has missing eligible keys. The estimate uses current database evidence and the same window as the background planner. A zero monthly balance takes precedence over a per-load warning. Approval returns to the plant’s **Weather history** row.

Preparation appears after approval of the current revision. Approval and Retry display their
result in that section. A successful Retry records which administrator cleared the load's stop
reason or the service access hold. Repeating the same action leaves a single audit entry.

## Entry points

- Screen: `regions/templates/admin/regions/region/setup.html`, rendered by `pyracast.platform_admin.plant_review.plant` at `/admin/plants/{id}/`. **Approve plant** posts `action=approve` with the shown revision, expected status, declaration fingerprint and, when present, provider site and credential revision. With a current site the action sits next to Validate. With a declaration and no current site it ends the Plant panel. `BindingActionForm.current_binding` checks the seen setup and approval rechecks it under lock. Edit plant is available before the first approval. The page reads the declarations and latest capacity rows together (`plants.approval.declarations`) so the capacity table and approval fingerprint use the same rows. `BindingActionForm.show_declaration` puts their hash (`fingerprint_of`) into the form, also on a page shown again after a refused action.
- The review states are In review, Approved, Suspended and Not approved. Technical details show the submission marked "In review" or the current configuration. Values include meter point (Energy delivered to the grid or Inverter output), mounting, production start and technical details revision, plus inverter capacity (MW AC) and EIC when given. Approval activates the submitted code as stored and never checks it again, also a code the platform administrator confirmed as registered.
- When a declaration includes an EIC, a labelled Production data status link appears above Validate and Approve with a provider site, or above Approve on its own. The link opens the [production row](epias-connection.md) on the same page. Rendering and approval use the recorded lookup. Approval uses the provider-site and review guards in every lookup state, and the metering cycle connects eligible approved plants separately.
- A fixed-panel declaration shows “Forecasts are not yet available for fixed panels.” in a callout that describes **Approve plant**. The message stays on the approved plant page. An approved single-axis plant shows “Forecast details missing.” when no details have been recorded.
- `POST /admin/plants/{id}/decision/` (reject when pending, suspend when approved) -> `plant_review.decision` -> `ReviewDecisionForm` -> `decide_review`; the same form carries the actions of flow `location-change`.
- Customer: `POST /api/tenants/{t}/regions/{r}/resubmit/` -> `pyracast.api.views.RegionResubmitView` -> `resubmit_region`, shown by `ReviewNotice` (`web/src/features/plant/review-notice.tsx`) on a rejected plant.
- Operations: `approve_region`, `decide_review`, `resubmit_region` (`pyracast.plants.approval`); `activate_submitted_plants` (`pyracast.plants.operations`); command `fixture_demo`. Customer view: the portfolio polling (`plant-portfolio`); `PlantWorkspace` shows the status tag and `ReviewNotice` for any status other than `approved`.
- Approval and decisions exist only in the console: no platform API, no record-browser action.

## Sequence

```mermaid
sequenceDiagram
    actor A as Platform admin
    participant S as plant_review.plant
    participant D as plant_review.decision
    participant O as plants.approval
    participant DB as PostgreSQL
    participant W as Dispatcher and worker
    actor C as Customer admin
    A->>S: POST action approve with seen status, revision and declaration
    alt form invalid or setup changed
        S-->>A: 400 setup page with error
    else current
        S->>O: approve_region
        O->>DB: BEGIN, lock region, check the seen revision and current site, lock its account and reread the site when present
        alt blocker such as unvalidated key revision, failed validation, rejected key, account off or settings missing
            O-->>S: ConflictError, rollback
            S-->>A: 400 setup page with the first blocker
        else already approved at this revision
            O-->>S: existing first provider job if present, no writes
            S-->>A: 302 plant page, already approved
        else stale status, revision or declaration, or status not approvable
            O-->>S: ConflictError, rollback
            S-->>A: 400 setup page with the reason
        else approve
            O->>DB: lock plants, store approval revision and moment, activate the declarations and location
            O->>DB: AuditEvent region_approved, one outbox mail per administrator, CollectionJob only with a site, COMMIT
            S-->>A: 302 plant page, Plant approved
        end
    end
    W->>DB: next dispatch tick sends the pending provider job when present
    A->>D: POST decision reject or suspend with reason
    D->>DB: lock region, compare expected revision and status
    alt stale, status not allowed, reason missing or invalid form
        D-->>A: 302 plant page with error message
    else current
        D->>DB: status along TRANSITIONS, AuditEvent with reason, outbox mail per administrator
        D-->>A: 302 plant page, Plant rejected or suspended
    end
    C->>DB: POST resubmit, lock region, rejected to pending, AuditEvent region_resubmitted
```

## Data

| Table | R/W | What |
| --- | --- | --- |
| `regions_region` | R/W | Locked. Approval sets `status`, `approved_revision`, `approved_at` and the optional `approved_binding`. Suspension keeps the approval fields. Returning to pending clears them. |
| `connections_sitebinding`, `connections_provideraccount` | R | Optional binding of the current revision with `validated_at` and `validated_credential_revision`, `health`; account locked for `credential_revision`, `enabled`, `authorized_at`, `authentication_failed_revision` |
| `plants_plant`, `plants_plantsubmission`, `plants_calibrationrun` | R/W, R, W | Plant locked, `current_configuration` set; the submission is the declaration while its `base_configuration` is the current configuration, and is kept after approval; pending or running runs become `superseded` |
| `plants_plantconfiguration`, `plants_plantevent` | R/W, W | New revision per plant whose declaration is a submission awaiting approval, or whose configuration belongs to another location revision. A new configuration copies the approved region revision, coordinates, time zone and optional site. |
| `metering_eiclookup`, `metering_epiasconnection`, `metering_epiascollectionjob` | R, R, R/W | The console reads the current lookup. A current enabled connection gets the new configuration's [production range](epias-collection.md). An unconnected match is reconciled later. |
| `forecasts_collectionjob`, `regions_auditevent` | R/W, W | With a site, the first `forecasts` job uses the approval time and local tomorrow. The `region_approved` event stores the site ID or null, `region_rejected` and `region_suspended` (the reason), `region_resubmitted` |
| `notifications_outboundmail` | W | One intent per active workspace administrator with a verified address, for approval, rejection and suspension, in the decision's transaction |

## Authorization

- Console: the console gate (`admin-console-access`): an active staff superuser with MFA evidence, a proof by the authenticator within the last hour for every request and a recent confirmation for every unsafe one. `admin_view` also adds CSRF.
- Operation: `require_platform_admin` (active staff superuser, no MFA check) first in `approve_region` and `decide_review`. Administrators are not tenant scoped. `resubmit_region` is a workspace-administrator operation (`authorize_change`, admin route `regions/{r}/resubmit/` under the `submission` throttle).
- Database: `region_approved_binding_fk` keeps the binding in the same region, `region_status_chk` limits values, `region_status_approved_revision_chk` requires an approval revision and moment. `collectionjob_binding_endpoint_scheduled_for_uniq` prevents a duplicate job. The operation checks validation for the current provider site when one exists.

## Failure paths

| Condition | Result |
| --- | --- |
| Anonymous, or not active staff superuser with MFA | Admin 302 to the admin login (anonymous to `/app/?next=<console path>`, signed in to `/app/`) |
| Missing CSRF token; request without the proof or confirmation of the console gate (`admin-console-access`); GET on `/decision/`; region missing or trashed | 403; 403 confirmation page, nothing stored; 405; 404 |
| Approve: hidden fields missing | Setup page 400 with field errors |
| Approve: blocker (binding unvalidated for this credential revision, last validation failed, key rejected, account disabled or unauthorized, settings missing), status not approvable (a rejected plant), plant without a declaration (`plant_submission_required`) | Setup page 400 with the reason in the focused summary. The first blocker is named. |
| Approve: stale status, region revision, binding or key revision | Setup page 400 with the reason in the focused summary. **Reload plant** opens the current review with fresh action fields. Approve plant and Validate are hidden until reload. |
| Approve: changed declaration | Setup page 400 with the current declaration and its refreshed fingerprint. The focused summary includes the reason and **Reload plant**. Approve plant stays available, with Validate when a current provider site exists. |
| Reject or suspend with stale revision or status, wrong status, no reason or one over 500 characters, or invalid fields | 302 and the refusal's message, "The review could not be applied..." or "Choose a review action..." |
| Resubmit: not a member / not an administrator / region not rejected or revision changed / body invalid | 403 `membership_required` / 403 `workspace_admin_required` / 409 `conflict` or `region_revision_changed` / 400 `invalid_request`; a plant already in review answers 200 unchanged |
| Lock wait over 5 s (`lock_timeout`) | Console write: nothing saved, redirect with a retry message; resubmit: 503 `busy` |

## Rules and invariants

- Lock order is region, provider account, plants. Approval rereads the site after acquiring the account lock so blockers see validation health committed under that lock. `validate_binding` and `claim` start with the region, so approval is serialized against validation and collection. A key replacement waits for the account lock.
- Status changes only along `regions.review.TRANSITIONS` through `set_review_status`: approve from pending or suspended, reject from pending, suspend from approved, resubmit from rejected, and a changed setup or location returns any of them to pending. A rejected plant is never approved; a suspended one is reinstated by approval.
- Approval checks the seen revision under the region lock before returning "already approved", including when neither revision has a site. An already approved binding still has its blockers checked. A repeated approval or decision reports "already" with no second audit row, job or mail. An approval that would change status refuses a stale status or declaration fingerprint. The fingerprint hashes each plant's id, name, dated capacity rows and declared technical values (numbers as floats, a negative zero as zero, and the production start as an ISO date). Approval compares it under the plant locks so changed values or names cause a refusal, and equal values can be approved.
- Approval and reapproval use the capacity list already saved on the plant.
- Reapproval after suspension preserves the first approval time at that location revision. It records an audit event and mail, and queues a provider job when the revision has a site.
- Suspension stops scheduling, publication and reminders. The provider uses `binding_is_current` and plant workflows use current approval. `dispatch_collections` sends the inserted job, and `claim` lets only the binding's first forecast job run outside configured clocks. A new configuration supersedes calibration runs and, with an enabled EPIAS connection, queues the initial EPIAS backfill. `PlantConfiguration` is immutable by convention only. `can_approve` repeats the approval precondition for the button only; the operation re-checks it.
- The decision reason lives only in the audit details and reaches every workspace member through `reviewed_at` and `review_reason` of the site list. A plant in review keeps its declaration editable: every technical edit while the region is `pending` or `rejected` is stored in its submission (`plant-configuration-revision`); resubmission never approves.

## Tests

- `tests/test_approval_without_site.py` covers approval, reapproval, location revision, mail intent and metering. `tests/test_approval_migrations.py` covers the provider path and stored approval state.
- Operation and concurrency: `tests/test_approval_rules.py` (shown declarations and their hash), `tests/test_review_transitions.py` (transition table, fingerprint, no second audit row), `tests/test_review_reason.py` (reason, resubmission, races, real API round trip), `tests/test_review_mail.py` (one intent per administrator, rolled back with the decision), `tests/test_domain.py`, `tests/test_jobs.py` (`test_concurrent_approvals_share_atomic_first_job`), `tests/test_site_onboarding.py` (materialization, re-approval, missing submission), `tests/test_account_rotation.py`.
- Boundaries: `tests/test_admin_setup.py`, `tests/test_admin_workspace.py` (decision guards, CSRF, `can_approve`), `tests/test_console_step_up.py`, `tests/test_console_failures.py`, `tests/test_admin_mfa_bootstrap.py`, `tests/test_routed_surface.py` (removed platform routes answer 404). Playwright: `web/integration/admin-csp.spec.ts` approves against live Django; `web/tests/regions.spec.ts` covers the rejection notice and resubmission and `web/tests/plant-onboarding.spec.ts` the customer refresh, both with a mocked API.
- Gaps: no test that `approve_region` or `decide_review` reject a non-superuser; no HTTP test for same-binding re-approval under a schedule.
