# Request a site location change and review it

A workspace administrator asks to move a plant's `Region` (coordinates and their derived time zone) from the plant's Location settings and may withdraw the request while it is pending. A platform administrator approves or rejects it in the operator console. Rejection and withdrawal change only the request. Approval rewrites the region, bumps its `revision`, sets it to `pending` and clears `approved_revision`, `approved_at` and `approved_binding`. The plant needs approval again at the new location. A plant that was never approved and has no connection for its location moves at once, without review.

Settings shows current coordinates and the pending request or latest outcome to everyone. A pending request names the requested coordinates beside its status. An editing workspace administrator can withdraw it. When no request is pending, an editing administrator can open Change location to enter a request. The disclosure explains that approving the move stops forecasts until the plant is approved at its new location. Viewers and blocked administrators see the same location and request information as plain text.

## Entry points

- `RegionSettings` and `LocationRequests` (`web/src/features/plant/region-settings.tsx`) render Settings > Location in `PlantWorkspace`; a support visit sees the administrator's form and can submit or withdraw with editing on. A single coordinate pasted into either field replaces its value. A pasted pair replaces both, following the same decimal and editing rules as [site onboarding](site-onboarding.md). The server derives the time zone from the rounded location.
- `GET|POST /api/tenants/{t}/regions/{r}/location-change-requests/` -> `LocationChangeRequestsView` (`src/pyracast/api/views.py`) with `LocationChangeInput` and `LocationChangeOutput`. Actor: workspace administrator (POST, throttled under `submission`), any member or bound support visit (GET). The view calls `request_location_change` (`src/pyracast/regions/operations.py`).
- `POST .../location-change-requests/{id}/withdraw/` -> `LocationChangeWithdrawView` -> `withdraw_location_change`. Actor: workspace administrator.
- Review: the plant page's "Location change requests" panel shows the great-circle distance of the move (`read_models.distance_km`) and a consequence block with one paragraph per consequence. It explains that the plant needs approval again at its new location. Approve and Reject post `approve_location` or `reject_location` to `POST /admin/plants/{region}/decision/`, handled by `platform_admin.plant_review.decision`. The overview and plant list link to this panel. The `RegionLocationChangeRequest` changelist is read-only.
- Console correction: `correct_location` (platform administrator) runs a request and its approval in one transaction from the plant details page before first approval (`plant-configuration-revision`). A pending request blocks direct correction. The console uses the shared number rule (`platform_admin.plants.PlantNumberField`) and recognizes pasted pairs (`admin-workspace.js`).

## Sequence

```mermaid
sequenceDiagram
    actor W as Workspace admin
    participant UI as RegionSettings
    participant V as LocationChangeRequestsView
    participant O as regions.operations
    participant DB as PostgreSQL
    actor P as Platform admin
    participant D as plant_review.decision
    W->>UI: submit coordinates and reason
    UI->>V: "POST with expected_revision and X-CSRFToken"
    alt not tenant administrator, region not live in tenant, or serializer error
        V-->>UI: "401, 403, 404 not_found or 400 invalid_request"
    else input accepted
        V->>O: request_location_change
        O->>O: "validate_location before BEGIN: range and derived zone"
        O->>DB: "BEGIN, lock tenant row, check admin membership, lock region row"
        alt unsupported point (before BEGIN), revision differs, other pending request, location unchanged or target taken
            O-->>V: "invalid_request, region_revision_changed, location_change_already_pending, location_unchanged or location_already_exists"
            V-->>UI: "409 or 400 with code and message"
        else new, or identical to the pending request
            O->>DB: "insert request and AuditEvent (new only)"
            opt region pending, never approved, no binding for its revision
                O->>DB: "move at once: request approved, revision plus one"
            end
            O-->>V: request
            V-->>UI: "201"
        end
    end
    P->>D: approve_location or reject_location
    D->>O: "approve or reject_location_change(expected_revision, expected_status, note)"
    O->>DB: "lock tenant row, region row, request row"
    alt request already decided
        O-->>D: "same decision returns it unchanged, other raises location_change_already_reviewed"
    else seen status or revision stale
        O-->>D: "conflict or region_revision_changed, request stays pending"
    else approve and target taken
        O-->>D: "location_already_exists, request stays pending"
    else approve
        O->>DB: "move region, revision plus one, status pending, clear approval fields, request approved, AuditEvent"
    else reject
        O->>DB: "request rejected, AuditEvent"
    end
    D-->>P: "302 with a success, info or error message"
```

## Data

| Table | R/W | What |
| --- | --- | --- |
| `regions_regionlocationchangerequest` | R/W | Insert with `base_revision`, canonical coordinates, `reason`; a binding replacement moves `base_revision` of the pending row; a decision or withdrawal sets `status`, `reviewed_at`, `decision_reason` and, for approve or reject, `reviewed_by` |
| `regions_region` | R/W | Locked. Approval rewrites location, timezone, `revision`, `status` and the three approval fields. The location revision guards the change. Other active regions of the tenant are read for the occupancy check |
| `regions_auditevent` | R/W | `location_change_requested`, `_approved`, `_rejected`, `_withdrawn`, each naming the request in `details.request_id`, and `_rebased` (binding replacement); each carries the region revision as it stands after the step. A `region_approved` row marks a plant as once approved |
| `accounts_tenant`, `accounts_membership` | R | Tenant row locked by every request, withdrawal and decision; administrator membership read by the route policy and `authorize_change` |
| `connections_sitebinding` | R | Read for the first-setup check only; old bindings and configurations keep their recorded location |

## Authorization

A [support visit](support-visit.md) sees this screen as the administrator does; its requests pass only while editing is on.

- View: `RoutePolicy` (`src/pyracast/api/permissions.py`) lists the request route as `GET` member and `POST` admin, the withdraw route as `POST` admin; session CSRF applies. `tenant_region` needs a live region of that tenant.
- Operation: `authorize_change` (tenant row lock, active administrator membership) opens request and withdrawal; `require_platform_admin` (active staff superuser) opens approve, reject and `correct_location`. The console adds its gate (`admin-console-access`): MFA evidence, a proof by the authenticator within the last hour for every request and a recent confirmation for every unsafe one.
- Database: unique `regionlocationchangerequest_region_uniq` (one pending request per region), check `regionlocationchangerequest_review_chk`, and `region_tenant_location_uniq` (6-decimal rounding, active regions) as backstop.

## Failure paths

| Condition | Result |
| --- | --- |
| Anonymous | 401 `not_authenticated` |
| Non-member, viewer on POST or withdraw, missing CSRF token | 403 `membership_required`, `workspace_admin_required`, `csrf_failed` |
| Region of another tenant, trashed or unknown; withdraw of an unknown or foreign request | 404 `not_found` |
| Unknown or missing field, coordinate out of range, reason over 1000 characters, `expected_revision` below 1 | 400 `invalid_request` with `fields` |
| A point outside the supported outline | 400 `invalid_request`, `fields.latitude` |
| Request or withdrawal on a suspended plant, checked under the region lock | 400 `plant_edit_blocked`; nothing is saved |
| Stale `expected_revision` / other pending request | 409 `region_revision_changed` / `location_change_already_pending` |
| Unchanged location / target held by another active location or requested by another pending request | 400 `location_unchanged` / `location_already_exists`, body `LocationRefusal` naming the holding or requesting location in `region_id` |
| Withdraw of an approved or rejected request | 409 `location_change_already_reviewed` |
| Lock wait over 5 s | API 503 `busy` with `Retry-After: 1`; the console redirects with "Another change to this record is in progress" |
| Console decision: invalid form, unknown or foreign request id | 302 with "Choose a review action..." or "The review could not be applied..." |
| Console decision: seen status or revision stale, request already decided the other way, approval onto an occupied location | 302 with that refusal's own message; the request stays as it was |
| Console decision: trashed or unknown plant | 404 |
| Console write without a recent authenticator confirmation | 403 confirmation page; nothing is saved |

## Rules and invariants

- Lock order is tenant row, region row, request row for request, withdrawal, approve and reject alike. `configure_binding` and `approve_region` lock only the region and so serialize with a review. A target is checked against other active regions and pending requests of the tenant at request time, and against active regions again at approval, after the status and revision checks.
- When `configure_binding` replaces a binding it bumps `revision` and moves the pending request's `base_revision` along (`location_change_rebased`), so the request stays approvable and the customer's replay at the new revision returns it; a pending request therefore always matches its region. A decision on a page opened before that sees `region_revision_changed` with the setup-changed message.
- Idempotency: an identical pending request (values, reason, revision) returns the existing row with 201; a repeated decision or withdrawal returns the stored row and the console says "already approved/rejected". A request moved at once (never-approved plant) is approved by its own administrator. Coordinates are rounded half-up to 6 decimals before storing and comparing; the decision note is trimmed and limited to 500 characters.
- Approval always sets `pending`, including from `rejected` and `suspended`. The dispatcher can still publish an outstanding morning job while the plant is in review. Its worker closes it as `stale` (`region_changed`) when claimed. A provider forecast job turns `stale` (`binding_not_current`) at claim or publication. An EPİAŞ job turns `superseded` at claim, failure or publication. A delivery from the previous revision becomes `skipped` (`schedule_or_authority_changed`) at claim or the transmit marker. At reapproval a replacement provider site, if saved, must match the current revision and pass validation. The console warns that the plant will need approval again at its new location. A request stays pending until an operator decides or the administrator withdraws it.

## Tests

- `tests/test_region_editing.py`: API boundary and validation, idempotent replay, trashed region, request rebased by a binding replacement (also concurrently on PostgreSQL), approval guards against a revision mismatch, new-binding requirement, concurrent requests and approvals on PostgreSQL, purge. `tests/test_location_change_workflow.py`: occupied and requested targets, withdrawal, decision refusals and their order, direct move of a never-approved plant, decision note. `tests/test_location_correction.py`: console correction. Also `tests/test_admin_workspace.py` (panel and queue), `tests/test_console_actions.py` (decision form), `tests/test_console_step_up.py` (recent confirmation), `tests/test_site_onboarding.py`, `tests/test_domain.py`, `tests/test_workspace_authorization.py`. `tests/e2e/test_admin_csp_spec.py` runs `web/integration/admin-csp.spec.ts` on a request seeded by `tests/support/browser.py` and asserts the rejection. `tests/test_admin_plant_console.py` (console decimal commas, suspended correction), `tests/test_admin_workspace.py` (distance; no zone text on a request). Playwright: `web/tests/regions.spec.ts` (mocked API, retry, pending tag, withdraw), `web/tests/site-setup.spec.ts` (server-derived locations, decimal commas, pasted pairs).
- Gaps: nothing asserts that queued work stops after approval; approval from `rejected` or `suspended` is untested.
