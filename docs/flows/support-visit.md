# Support visit

How a platform administrator enters one customer workspace for a fixed time to inspect or
edit on the workspace's behalf.

## Where

- `src/pyracast/accounts/support.py` — visit lifecycle, expiry and `has_live_support_visit`.
- `src/pyracast/accounts/authorization.py`, `src/pyracast/api/middleware.py` — workspace
  access resolution and read-access logging.
- `src/pyracast/api/permissions.py` — route access policies (`MEMBER`, `ADMIN`, `PERSONAL`,
  `DIRECT_ADMIN`).
- `src/pyracast/retention.py` — retention of ended visit records (`ended_support_visits`).

## How it works

1. Opening a visit from the console requires a reason and a current
   [console proof](platform-console.md) (by passkey once the operator holds one).
2. The visit starts read-only. Turning editing on requires an enrolled passkey and a passkey
   console proof; editing stays on until turned off or the visit ends.
3. The visit ends on Leave, at its deadline, on sign-out, when platform rights or the second
   factor are lost, or when a database restore with a hold ends all sessions
   ([backups](host-supervision-and-alerting.md#backups)).

## Must hold

- **One visit per operator:** an account holds at most one live visit at a time.
- **Route access policy:** ordinary workspace reads pass; mutations require editing enabled
  (otherwise refused with `SUPPORT_READ_ONLY`). Two policies always refuse support visits:
  - `Access.PERSONAL` (routes a member uses for themself, e.g. change-request seen/withdraw and
    desk outage receipt acknowledgement).
  - `Access.DIRECT_ADMIN` (workspace administrator-only routes such as `feed-tokens/` GET, POST,
    DELETE and rotate) — refused on **both reads and writes** with `PERMISSION_DENIED`.
- **Direct workspace administrator duties:** a visit can read terms status and stopped forecast
  addresses, but accepting terms or resuming a stopped address requires the workspace
  administrator.
- **Console isolation during a visit:** `has_live_support_visit` blocks operator console
  actions across every session of that operator, including market-collection controls, plant
  connection/reconnection, weather authority and grid-cell review, market rules, outreach mail
  and call records, workspace designation, trial roles and trial adoption.
- **EIC editing and replay:** ordinary EIC changes on an approved plant run through an editing
  visit (never confirming a check-character-failing code); confirmation retries recheck visit
  access and editing under lock and record no second change.
- **Audit and privacy:** successful support reads re-verify the visit under lock and log access
  before returning data (`api/middleware.py`; logging failure returns an error instead of
  data); each mutation logs with the visit in the same transaction by method, resource and
  site only. Customers see Pyracast support as the actor and no email names who acted. Visits
  store nothing on the device, and ended records expire per `src/pyracast/retention.py`.
