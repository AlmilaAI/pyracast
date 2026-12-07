# Tenant, role and platform-administrator authorization

Every API request carries an allauth browser session and is checked in up to three places: the route's access policy, a tenant scope in the view or queryset, and a role check inside the application operation under a tenant row lock. A workspace has at most one `admin` and can have any number of `viewer` members. An account with either platform flag (staff or superuser) cannot belong to a workspace. A verified platform administrator can open a [support visit](support-visit.md) from the console.

## Entry points

- `ROUTE_POLICIES` in `src/pyracast/api/permissions.py`: access (`public`, `account`, `member`, `admin`, `personal`) and optional throttle per route pattern and method, applied by the one default permission class `RoutePolicy` (`REST_FRAMEWORK` in `src/pyracast/settings.py`). A route without a policy is refused; a method the route does not list answers 405.
- One mechanism in `src/pyracast/accounts/authorization.py`: a `WorkspaceAccess` is `Member(user)`, `Support(visit, act)` or `Platform(user)` (`act`: the request's method, resource, site, client address and mark); `authorize` (reads) and `authorize_change` (writes, inside the operation's transaction) turn it into an `Authority` (`tenant_id`, acting `user`, `administrator`, own `membership`), with an optional `role`. The route policy builds `Member` or `Support` (`visit_in_progress` checks the named visit), `access_of` and `member_of` hand it to the view. Also `platform_accounts`, `is_platform_admin`, `require_platform_admin`, `has_platform_admin_session`, `requires_admin_mfa`.
- Tenant scope in views: `pyracast.api.views.tenant_region`, `ScopedView.plant_queryset` (`pyracast.plants.api`), `pyracast.plants.sites.site_queryset`, `TrashedRegionsView.get_queryset`.
- Operator surfaces: `pyracast.platform_admin.site.PlatformAdminSite.has_permission` guards `/admin/`. Console views, calibration commands and `fixture_demo` (DEBUG only) pass `Platform(user)` to shared workspace operations; only `platform_admin/` and `management/commands/` construct it. Commands `import_historical_reference`, `normalize_reference_capacity` and `restore_provider_snapshots` load a user by name and rely on `require_platform_admin`. `configure_plant` and `import_production` pass `Member(user)` and need a workspace administrator membership.
- Frontend: `WorkspaceCapabilities` and `useCanManageWorkspace` in `web/src/ui/workspace-access.tsx`. The workspace shell uses the role from `GET /api/tenants/`, which answers a visit with the visited workspace as its administrator; `capabilities(role, visit)` gives the same controls to both.

## Sequence

```mermaid
sequenceDiagram
    actor U as Caller
    participant P as Authentication and RoutePolicy
    participant V as View
    participant O as Operation
    participant DB as PostgreSQL
    U->>P: "request with session cookie and CSRF token"
    alt no active session user
        P-->>U: "401 not_authenticated"
    else CSRF failure on a signed-in mutation
        P-->>U: "403 csrf_failed"
    else route or method without a policy
        P-->>U: "403 permission_denied or 405 method_not_allowed"
    else member or admin route
        P->>DB: "active membership of the URL tenant, no lock"
        P-->>U: "403 membership_required or workspace_admin_required"
        V->>DB: "tenant, region, plant scoped lookup"
        V-->>U: "404 not_found for an object outside this tenant"
        V->>O: "workspace access, tenant_id, validated input"
        O->>DB: "BEGIN, membership, SELECT tenant FOR UPDATE, membership again"
        opt lock wait over 5 s
            O-->>U: "503 busy"
        end
        alt demoted, removed or deactivated since the policy check
            O-->>U: "403 and rollback"
        else still holds the role
            O->>DB: "write and COMMIT"
            O-->>U: "2xx"
        end
    end
```

## Data

| Table | R/W | What |
| --- | --- | --- |
| `accounts_membership` | R | Role per (tenant, user); unique pair, one `admin` per tenant (partial unique). Written by invitation, removal and reassignment flows |
| `accounts_tenant` | R, `FOR UPDATE` | Lock row of every writer that checks a role (`authorize_change` for a member or the platform), and of `reassign_workspace_admin`; first among the workspace rows. Account erasure holds it `FOR NO KEY UPDATE` (`account-erasure`): that conflicts with a writer's `FOR UPDATE`, while a foreign-key check (`FOR KEY SHARE`) waits only for `FOR UPDATE` |
| `auth_user`, `mfa_authenticator`, `django_session` | R; `auth_user` `FOR NO KEY UPDATE` before workspace rows where a transaction locks the person | `is_active` joined into membership queries; `is_staff`, `is_superuser`; `has_mfa_evidence` needs a live authenticator whose id is in the session's authentication records |
| `regions_region` | R | Only table below the tenant with `tenant_id`; plants and deeper rows reach it through `region_id` |

## Authorization

- Authentication: `pyracast.api.authentication.SessionAuthentication` ignores inactive users, enforces CSRF for signed-in mutations and sends `WWW-Authenticate: Session`, so an anonymous caller gets 401.
- Policy: `RoutePolicy` needs a signed-in user unless the route is `public`. On tenant routes, `visit_in_progress` checks a named visit against the session and workspace, or else `authorize` reads the active membership once with the route's role (`admin` routes need the administrator; `member` and `personal` routes any member). A valid visit reads every tenant route with GET or HEAD as the workspace administrator; any other method passes only while the visit's editing is on (else `support_read_only`), and every `personal` route answers `permission_denied` before the view runs, so a route added later needs no visit-specific line. An unsafe method on a `member` route reaches the operation, which checks the member's role again.
- Reads: `authorize` rechecks whether the visit is open for this workspace, refreshes the active membership or checks the platform account. Its `Authority` supplies administrator visibility and every action flag; personal fields (unread markers, own requests, own pending markers) read the person's own `membership`, which a visit and the platform do not have.
- Operation: `authorize_change` reads the membership, takes the tenant lock only for a caller who has one, and reads it again, so a later demotion or deactivation wins over the policy; for the platform it checks the account and takes the tenant lock; for a visit it locks the operator's account, the visit and the tenant and only then requires the account active, staff and superuser, the visit open, before its deadline and of this tenant, and editing on, then records the change once per request (`support_changed`); a removal locks the target member's account before these. `role=viewer` refuses the admin on proposals. The five personal operations (`submit_production`, `submit_incident`, `withdraw_request`, `mark_all_seen`, `mark_seen`) take `Member` only and their views obtain it with `member_of`, which refuses any other access; `withdraw_request` and `mark_seen` also check authorship by `proposer_membership_id`. A nested operation (approval applying a change, a confirmed candidate creating an outage) receives its caller's access and tenant id unchanged. Every actor column stores `Authority.user`.
- Platform: `is_platform_account` in the session reports either platform flag. Console admission (`is_platform_admin` and `has_platform_admin_session`) requires both flags, an active account and authenticator evidence. Console pages use the one-hour proof and console writes use recent confirmation, including the proof offered on the support entry form. Tenant routes authorize a platform account only by a visit; its writes need the visit's editing switch, which a passkey proof within five minutes turns on. Console views and calibration commands pass `Platform(user)` to shared operations, whose `authorize_change` checks `require_platform_admin` and locks the tenant row; inviting a workspace administrator needs `Platform`. EPIAS connection management, provider setup, review decisions and administrator reassignment remain console operations.
- Database: `membership_platform_account_guard` takes `FOR SHARE` on the account before a membership insert or change of account, rejecting a missing account immediately and rejecting either platform flag. `user_platform_flags_guard` rejects an account insert or an update to its ID or platform flags when the resulting account has either flag and a membership at that ID. It also covers account replacement and ID changes while the membership foreign key is deferred. At READ COMMITTED membership writes and platform flag updates serialize on the account row. Migration `accounts.0012_platform_accounts_hold_no_membership` installs both triggers, scans existing memberships under the trigger DDL locks and excludes `joined` as a visit closing in one transaction. Conflicting memberships are reported by account ID, workspace ID and role. A conflict or a historical `joined` visit rolls back the migration and preserves the existing rows.

## Failure paths

| Condition | Result |
| --- | --- |
| Anonymous or inactive user | 401 `not_authenticated` |
| Signed-in mutation without a valid CSRF token | 403 `csrf_failed` |
| Caller without active membership or a visit header | 403 `membership_required` |
| Mismatched or ended visit | 403 `support_ended` |
| Valid visit using a `personal` route | 403 `permission_denied` |
| Valid visit sending a write while editing is off | 403 `support_read_only` |
| Member without the `admin` role on an admin route | 403 `workspace_admin_required` |
| Admin submits a change request | 403 `admin_edits_directly` |
| Operator operation without active staff superuser | 403 `platform_admin_required` |
| Route without a policy; method the route does not list | 403 `permission_denied`; 405 `method_not_allowed` |
| Row not in the URL tenant, trashed meanwhile, or a request the caller did not propose under the current membership | 404 `not_found` from `get_object_or_404` in a view or `.get()` in an operation |
| Demoted, removed or deactivated between policy and operation | 403 (`workspace_admin_required` or `membership_required`) and rollback |
| Tenant lock not acquired within 5 s | 503 `busy`, `Retry-After: 1` |

A signed-in 403 also writes an `authorization_denied` or `csrf_refused` security line (`docs/flows/audit-trail.md`).

## Rules and invariants

- Lock order ([decision record](../ARCHITECTURE.md#tenancy-and-authorization)): a person's account rows before the workspace rows, which start at `accounts_tenant`, then region, plant, request rows. Member removal checks caller and target before locking, so an outsider never queues for the tenant lock, then locks the member's account rows (`lock_account`) only when the target is a member of this workspace and rechecks the target under the tenant lock. A write's role check is repeated under the tenant lock, so a reassignment waits for in-flight writers and later writers see the new admin.
- The policy is only a first gate; correctness depends on the repeat inside the operation.
- A proposal is bound to the membership id, so a removed and re-added member cannot recover old authorship. `lock_timeout` is 5 s, `statement_timeout` 60 s (`background/deadlines.py`, `DATABASES` in `src/pyracast/settings.py`).
- Role strings are `admin` and `viewer`; "member" in a policy means any active membership.
- `site_queryset` only prepares a tenant-filtered selection; access comes from the policy and the operations.

## Tests

- `tests/test_route_policy.py`: every routed view and method has one policy, the table equals the reviewed matrix, each role and a visit meet it over HTTP, a route added at test time is read in a visit without a visit line, the personal routes are exactly five, unlisted routes and methods are refused.
- `tests/test_workspace_authorization.py`: viewer 403 on 19 mutating routes, every application mutation against viewer, outsider, platform, demoted and inactive actors, transfer-versus-writer race. `tests/test_authorization.py`: `authorize` and `authorize_change` for each access, no `platform` parameter left, an outsider not queueing for the tenant lock, list reads not waiting for it. `tests/test_customer_answers_unchanged.py`: members' and administrators' answers and invitation emails equal the recorded snapshot. `tests/test_change_request_boundaries.py`: member exception, non-admin decisions, deactivated actors.
- `tests/test_platform_workspace_authority.py` (console authority without membership, the tenant API treats the platform administrator as an outsider), `tests/test_platform_admin_agreement.py` (console, session and operations agree on active, staff, superuser and second factor), `tests/test_epias_authorization.py`, `tests/test_api.py` (cross-tenant), `tests/test_account_security.py` and `tests/test_step_up.py` (MFA evidence), `tests/test_session.py` (`can_admin`). Playwright: `web/tests/workspace-roles.spec.ts`, `web/tests/change-requests.spec.ts`.
