# Support visit

The platform administrator can open one workspace for 30 minutes and use it as its workspace
administrator does. Looking is recorded silently. Changing needs the editing switch, which a
passkey turns on; every change is recorded and the workspace shows that Pyracast support made it.

## Entry points

- The workspace console opens a visit with `POST /admin/workspaces/<id>/open/`.
- `GET /api/session/` projects the current visit and its `editing` state;
  `POST /api/session/support/editing/` with `{"editing": true|false}` switches editing and
  `POST /api/session/support/end/` leaves.
- `GET /api/tenants/` with the visit header answers the visited workspace's row only, recorded
  as a read of `tenants`.
- The console's Support visits record can be filtered by workspace.

## Sequence

```mermaid
sequenceDiagram
    actor A as Platform administrator
    participant C as Console
    participant D as PostgreSQL
    participant W as Workspace API
    A->>C: Start support visit with a reason
    opt confirmation due
        A->>C: Confirm with passkey or bridge code
    end
    C->>D: Lock account, close any previous visit and record entry
    C-->>A: 303 to the workspace
    A->>W: Read with session tag and visit ID
    W->>D: Check access and record first successful read
    W-->>A: Workspace administrator data
    A->>W: Turn editing on
    W->>D: Lock account and visit; check the visit, then the passkey proof
    opt no passkey proof within 5 minutes
        W-->>A: 401 step-up; confirm with the passkey and repeat
    end
    W->>D: Record the switch
    A->>W: Save a change
    W->>D: Lock account, visit and workspace; check editing; record the change with it
    W-->>A: The administrator's answer
    A->>W: Leave
    W->>D: Close the matching visit once
    W-->>A: 204
```

## Data

- `accounts_supportvisit` stores the administrator, workspace ID and name, reason, session tag
  digest, start, deadline and closing. `accounts_supportread` records the first successful GET
  for each resource and site. The resource is the route without its workspace prefix, its IDs and
  its final slash (`regions/plants/forecast`, `change-requests`, `trash/regions`); the site is the
  route's region.
- `accounts_supportediting` holds each switch of editing; the last row written is the state and
  none means off. `accounts_supportchange` holds one row per changing request (method, resource, site,
  request mark), never values, names or addresses; the change itself stays in the product's own
  records with the operator as actor. The [console visit record](admin-console-access.md) displays
  localized subjects and actions for the stored activity.
- Personal fields and actions (unread markers, own pending requests, withdrawal, seen marks,
  proposals) are absent; the personal inbox filter answers empty.
- PostgreSQL permits one open visit per account, one closing per visit and one change row per
  request mark. Visits, reads, switches and changes are retained for at least 365 days.
- Security lines `support_entered`, `support_read`, `support_editing` (`reason` on or off),
  `support_changed` (resource, method, site) and `support_closed` carry IDs. Entry alerts the
  operator after the transaction commits.

## Authorization

Entry checks the console's one-hour proof before it looks up the workspace. When the five-minute
confirmation is due, pressing **Start support visit** opens the passkey prompt and submits that
form after success. Closing the prompt preserves the reason and returns focus to the button.
The entry rechecks the live passkey confirmation under the account locks. During the bootstrap
bridge, the form sends the reason and authenticator code together and checks the code under the
account locks. The visit opens in its own transaction. Reopening the same visit returns to its
original deadline.

A visit requires both headers, the original session, current platform authority and a matching
workspace. One rule decides every tenant route by method: a GET or HEAD answers as for the
workspace administrator; any other method passes only while editing is on, else
`support_read_only` before the view runs; a route a member uses for themself (`personal`) answers
`permission_denied` whatever the switch. A route added later needs only its ordinary policy.
Every change then passes `authorize_change`, which locks the operator's account, the visit and the
workspace and only then requires the account active, staff and superuser, the visit open, before
its deadline and of this workspace, and editing on, and records the change in the same transaction. A refused
or failed change records nothing; a request that reaches several operations records once.
The switch accepts a JSON boolean. It checks the account and visit under their locks and closes an
expired visit with `support_ended`. Turning editing on requires an enrolled passkey and a passkey
confirmation within five minutes. A missing key returns `passkey_required`. Both visit entry and
the editing switch compare the session's confirmation with the current credential state while
holding the account lock. A credential change ends the earlier confirmation and preserves sign-in.
The switch returns the step-up 401 for stale proof and records an `authorization_denied` line
through the refusal throttle.
Turning editing off needs no fresh proof. Editing lasts until switched off or the visit ends.
Without the visit header, tenant access requires an active membership.

The app shows the administrator's own shell and screens with a strip above them: Support visit,
the deadline, the Editing switch and Leave. It keeps no workspace data on the device and offers no
Account, install or console link. A save refused because editing is off shows its message where it
was made and beside the switch, moves focus to the switch and keeps the typed values. The strip
turns amber while editing is on. A switch whose answer is lost, also the one sent after the passkey,
reads the session to show the state the visit holds. Leave with unsaved input asks "Leave without
saving?" first. Stay keeps the input and the visit. Leave hides the workspace and opens the console
once the end is answered. While Leave is pending the strip keeps only its identity, deadline and
disabled Leave button. If Leave fails, the recovery heading receives focus and uses the error as
its accessible description. The strip offers Leave again and the recovery screen links to the
original console workspace. While a retry is pending, the error and console link stay visible,
and the Leave button keeps focus while unavailable. If the retry fails, the heading receives focus
with the latest error. An ended visit shows a focused heading and a primary link to that console
workspace.

The bound document opens every address under the visited workspace; an address the app does not
know shows a localized not-found heading and a Plants link inside the active visit shell. Account
and foreign workspace paths return to Plants before their screens mount. Production CSV, plant CSV
and the Comparison workbook download as for the administrator; the app itself still keeps nothing
on the device.
A new document outside the visited workspace opens without the visit, and reopening the workspace's address resumes it.

## Failure paths

- Entry without the console proof answers 403 with the confirmation page and returns to the
  console workspace after confirmation. Invalid entry fields answer 400 on the workspace page.
- A passkey entry without fresh confirmation answers 400 with the reason kept and no visit opened.
- A change waiting for the visit's locks decides on what it finds once it holds them: a switch off
  answers `support_read_only`; Leave, the deadline or lost rights answer `support_ended`. A visit
  request answered at or after the deadline closes the visit as expired once its own transactions
  are over.
- A GET whose read record cannot be saved answers 500. Refused requests and HEAD write no read row.
- Leave is idempotent. Replacement, sign-out, loss of authority and expiry end access. An expired
  visit records its deadline as the closing time. The old visit header returns `support_ended`.

## Rules and invariants

A visit sends exactly what the administrator's same act sends; no email names who acted and no
email reports a visit. Opening, reading and switching send nothing, create no membership and mark
no outcomes seen. Customers see a platform account's acts as Pyracast support. The visit document
stops its visit in the session store on Leave, at the deadline, on a `support_ended` answer and
on a session read without its visit; stopping clears the query cache, unmounts the screens and is
final for the document.

## Tests

`tests/test_support_entry.py`, `tests/test_support_access.py`, `tests/test_support_refusals.py`,
`tests/test_support_editing.py`, `tests/test_support_changes.py`,
`tests/test_support_figures.py`, `tests/test_support_records.py`, `tests/test_support_screens.py`,
`tests/test_workspace_answers_unchanged.py`, `tests/test_customer_answers_unchanged.py`,
`tests/test_support_read_resource_migration.py`, `tests/test_lock_order.py` and the visit cases
in `tests/test_route_policy.py` cover entry, access, editing, records and PostgreSQL constraints.
`web/tests/support-visit.spec.ts`, `web/production-tests/saved-pages.spec.ts` and
`web/integration/support-visit.spec.ts` cover the app, device and console workflow.
