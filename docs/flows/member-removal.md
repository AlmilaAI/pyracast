# List workspace members and remove a viewer

A workspace administrator opens the Members screen, sees the active members and removes a viewer through a confirm panel. Removal ends the viewer's access to that workspace at once, removes the departing member from forecast email recipients while keeping the saved visibility mode, closes matching pending invitations and writes an audit row. The user account, other memberships and workspace resources are kept.

## Entry points

- `web/src/features/workspace/workspace-members.tsx` `WorkspaceMembers` at `/app/w/<tenant>/members/` (`MembersPage`, administrators only) renders `web/src/features/workspace/members/member-list.tsx` `MemberList`. The remove panel is one `removal` union (idle, confirming, pending, success, error) around `web/src/ui/action.tsx` `ConfirmAction`; the button shows only for viewers other than the signed-in user.
- Actor workspace administrator: `GET /api/tenants/{t}/members/` -> `pyracast.api.workspaces.WorkspaceMembersView` (active members and `plants_at_recipient_limit`); `DELETE /api/tenants/{t}/members/{u}/` -> `WorkspaceMemberView`, which calls `pyracast.accounts.operations.remove_workspace_member` (routes in `src/pyracast/urls.py`, both `ADMIN` in `ROUTE_POLICIES`).
- Platform console: `GET|POST /admin/workspaces/{id}/members/{user_id}/removal/` (`pyracast.platform_admin.tenant_views.member_removal`) shows a confirmation page and calls the same operation with `Platform(user)`. It refuses removal of the workspace administrator. A GET on someone who is no longer a member answers 404.
- `pyracast.notifications.recipients.remove_member_recipients` is called only by that operation; no command, script or job removes members.

## Sequence

```mermaid
sequenceDiagram
    actor A as Administrator
    participant UI as MemberList
    participant V as MemberView
    participant Op as remove_workspace_member
    participant Rc as remove_member_recipients
    participant DB as PostgreSQL
    UI->>V: "GET members/ (route policy admin, no lock, 200 active members)"
    A->>UI: "Remove, then Confirm"
    UI->>V: "DELETE members/{u}/ with X-CSRFToken"
    alt not authenticated, no CSRF token or not administrator
        V-->>UI: "401 or 403 from session auth, CSRF or the route policy"
    end
    V->>Op: "workspace access, tenant_id, user_id"
    Op->>DB: "BEGIN, check admin and the target without a lock"
    opt target is the administrator or the actor
        V-->>UI: "400 workspace_admin_not_removable, nothing locked"
    end
    opt no membership here at the first read
        Op->>DB: "savepoint, lock tenant, check admin again, read the target again, lock no account"
        alt still no membership
            V-->>UI: "204 and nothing written"
        else joined while the tenant lock was awaited
            Op->>DB: "roll back to the savepoint, releasing the tenant lock"
        end
    end
    Op->>DB: "lock the member's account rows, lock tenant, check admin again, read target membership"
    alt no membership here any more
        V-->>UI: "204 and nothing written"
    else target became the administrator meanwhile
        V-->>UI: "400 workspace_admin_not_removable, rollback"
    end
    Op->>DB: "read all EmailAddress rows and the primary email of the target"
    Op->>Rc: "tenant, membership pk, account id, current verified addresses"
    Rc->>DB: "lock regions, read verified holders, delete affected recipients and ties, advance revisions, revoke delivery rows"
    Op->>DB: "close pending invitations, insert removal row, delete membership, COMMIT"
    opt any lock wait over 5 s (account rows, tenant, region)
        V-->>UI: "503 busy, Retry-After 1, rollback"
    end
    V-->>UI: "204, then UI refetches the workspace queries"
```

## Data

| Table | R/W | What |
| --- | --- | --- |
| `accounts_tenant` | R (lock) | `FOR UPDATE` row; serializes with administrator reassignment, invitation acceptance and mail transmission |
| `accounts_membership` | R/W | admin check, target lookup, delete of the target row |
| `auth_user`, `socialaccount_socialaccount`, `mfa_authenticator` | R (lock) | The member's account rows (`lock_account`), taken before the tenant; `auth_user` also gives `is_active` in the list and the primary email |
| `account_emailaddress` | R (lock) | All stored addresses are used to close invitations. Nonblank verified addresses supply direct forecast keys |
| `regions_region` | R (lock) | tenant regions locked in pk order |
| `notifications_reminderrecipient`, `notifications_reminderrecipienttie` | R/W | the departure rule below deletes rows and ties; nothing is added |
| `notifications_reminderschedule` | R/W | `revision` advances once where a recipient row or tie was deleted; no other column is written |
| `notifications_remindermemberrole` | D | the member's choices go with the membership (cascade) |
| `notifications_notificationdelivery` | R (lock) | Lock affected open deliveries in primary-key order before their candidate rows. Transport completion also takes this row lock |
| `notifications_deliveryrecipient` | R/W | Revoke unauthorized candidates in open deliveries (`pending`, `retry`, `sending`, `uncertain`). The stored roles are preserved |
| `accounts_workspaceinvitation` | W | pending invitations to the member's addresses get `revoked_at` and `revoked_reason` `member_removed`; the deadline is kept |
| `accounts_workspacememberremoval` | W | append-only audit row; the console reads it to tell a repeated removal from an unknown member |

## Authorization

- Authentication: `SessionAuthentication` (`REST_FRAMEWORK` in `src/pyracast/settings.py`); inactive users count as anonymous, DELETE needs the CSRF header.
- Route: `RoutePolicy` (`pyracast.api.permissions`) requires an active administrator membership of the tenant for both methods, read without a lock; the list takes no tenant lock either.
- Operation: `authorize` repeats the check without a lock, then `authorize_change` under the tenant lock after the account rows are locked; a target that was no member at the first read is read again under the tenant lock alone, and one that joined meanwhile is removed through the account-first path (`Member` from the API, `Platform` from the console); platform superusers and administrators of other tenants are rejected on the API (a platform administrator uses the console route). Target lookup is filtered by `tenant_id`.
- Database: `membership_tenant_administrator_uniq` and `membership_tenant_user_uniq` only; nothing forbids deleting the administrator row. The hidden UI controls are convenience, not enforcement.

## Failure paths

| Condition | Result |
| --- | --- |
| Not signed in or inactive user | 401 `not_authenticated` with `WWW-Authenticate: Session` |
| Missing CSRF token | 403 `csrf_failed` |
| Actor is not a member of that tenant, or the tenant is unknown | 403 `membership_required` |
| Actor is a viewer | 403 `workspace_admin_required` |
| Target is the workspace administrator | 400 `workspace_admin_not_removable` |
| Target has no membership in the tenant, or unknown user id | 204, no audit row, no side effect |
| Any row lock (account rows, tenant, region) not acquired within `lock_timeout` 5 s | 503 `busy`, `Retry-After: 1`, rollback |
| Another request of the same session holds the session advisory lock over 5 s | 429 `session_busy`, `Retry-After: 1` (`pyracast.accounts.session_lock`) |
| The 60 s `statement_timeout`, or a deadlock | 503 `request_timeout` / `database_conflict`; rollback leaves invitations, recipients and membership unchanged |
| Other exception in the operation | 500 `server_error`, rollback |
| Concurrent DELETE | second request waits for the tenant lock, finds no membership, returns 204 (503 if the wait exceeds 5 s) |
| UI receives an error | error Notice with the server message; the workspace queries (members, invitations, tenant list) are refetched after every attempt |

## Rules and invariants

- The lock order is the member's account rows, tenant, regions, affected typed recipients, ties, affected open deliveries and their recipient rows. Each set uses primary-key order. The absent-member recheck takes the tenant alone and releases it by rolling back to a savepoint if the member joined while it waited. The account-first path then reads the membership and verified addresses again. The workspace administrator is protected before and after locking. `tests/test_lock_order.py` exercises this through workspace removal and the platform console.
- The transmit marker and removal serialize on the same workspace and region. A marker committed first fixes the current attempt's envelope, and the member may receive that attempt. An open candidate that loses authorization is revoked for any later attempt after a known not-sent outcome. When transport completion commits first, its ended delivery is preserved.
- Removal is idempotent and writes the audit row only when a membership was deleted. The workspace administrator's role blocks self-removal in the app. Platform accounts hold no memberships. The `workspace_member_removed` security event is written after commit.
- Invitation closing uses every `EmailAddress` row plus the sign-in email, case-insensitively, over the workspace's open, unexpired invitations. Only current nonblank verified addresses supply direct forecast keys. The forecast key folds ASCII `A`–`Z` and preserves other characters.
- A typed row is deleted when the departing account is the only verified holder of its key, or when its nonempty tie set consists entirely of departing memberships. The holder read includes inactive accounts and runs after the region locks. Otherwise the row stays and only its departing ties are deleted. The same rule applies to a destination updated during confirmed address replacement. Each schedule that loses a typed row or tie advances its revision once, with its configuration and remaining roles preserved.
- Open candidates are rechecked against the effective recipient list after the row changes and without the departing membership. A direct key is rechecked in the departing workspace. A former address carried by a tie is rechecked only on that tie's own schedule. An independently authorized recipient remains eligible. Revocation persists if an administrator later adds the address back, and the fresh list applies to new slots.
- The remaining recipients are placed by the ordinary rule from the choices that remain. So an address the person shared with a remaining member follows that member's own choice or the default, which can be To or Cc; a typed address delivered only through the person's tie stops until an administrator saves the list again; and when the only To leaves, the default fills To as after any save.
- Earlier addresses can remain as independent destinations. [Account erasure](account-erasure.md) also checks current verified keys in other workspaces.
- Recipients are tied to the membership pk, so a rejoin gets a new pk and cannot revive an old slot. Terminal deliveries keep their history; the member's change requests stay pending for administrator review, and a rejoined member does not see them again.
- Sessions are not ended. Access disappears because each request re-reads the membership; open tabs of the removed user see 403 `membership_required` on workspace routes and lose the workspace at the next tenant list read (every 120 s).

## Tests

- `tests/test_workspace_member_removal.py`: CSRF, live-session access loss, preservation of account and resources, rejected actors, administrator target, unknown target, invitation closing, audit rollback, concurrent removal, serialization with transfer and acceptance (operation level, not HTTP), the two administrators removing each other, addresses verified or accepted while the removal runs.
- Recipient effects: `tests/test_reminder_recipient_rows.py`, `test_reminder_revision.py`, `test_notification_groups.py`, `test_notification_group_boundaries.py`, `test_notification_recipient_history.py`, `test_notification_revocations.py`, `test_reminder_addressing_departure.py` (the departure only deletes, shared holders, a save previewed before a departure, revocation by key). Proposals: `tests/test_change_request_boundaries.py`, `test_change_request_concurrency.py`. HTTP failures: `tests/test_workspace_http_failures.py`; lists without a tenant lock and viewer 403: `tests/test_workspace_authorization.py`; response shape: `tests/test_workspaces.py` `test_workspace_invitation_api_is_scoped_and_never_returns_secrets`. Console: `tests/test_admin_workspace_management.py`, `tests/test_platform_workspace_authority.py`.
- `tests/test_forecast_email_departure.py` covers verified-only ownership, former ties, shared keys, inactive holders and the queued and next-slot wire envelopes after removal.
- `web/tests/workspace-member-removal.spec.ts` (mocked API): 320 and 390 px panel, cancel, buttons disabled while pending (one DELETE), 400 refetch, 403 role loss, workspace switch.
- Gaps: no test of the `is_active` listing filter; no browser test against the real backend.
