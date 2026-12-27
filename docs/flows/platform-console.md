# Platform console

The Django console under `/admin/` (`src/pyracast/platform_admin`) lets platform administrators
review plants and workspaces, change settings and read records.

## Entering the console
- Only an active staff superuser with a live second factor enters, checked on every request
  ([proof windows](../ARCHITECTURE.md#authentication-and-sessions)).
- Mount every view through `pyracast.platform_admin.site.PlatformAdminSite`, which checks the proof
  (`src/pyracast/accounts/console_proof.py`); operations recheck role, not factor.
- The window runs from the proof, not from use, and ends early when its passkey is removed or a
  credential changes in another session. A form sent later asks for the passkey at the button and goes on.
- No sign-in form exists; the admin flag in `src/pyracast/api/session.py` must match this gate, or
  `/admin/` and `/app/` redirect to each other.

## Market collection
- It shows official unit collections and shared meter feeds with their state and incidents; plant schedules show active capacity refusals.
- Stop, Reopen and Check again are logged under the public identity and unavailable during support visits.
  Stop and Reopen need a reason and the displayed version; Stop needs zero active subscriptions and deletes nothing.
- Rechecking a stopped unit keeps daily collection stopped; returning subscribers reopen it.

## Records and pages
- Record lists are read-only for models in `src/pyracast/platform_admin/records.py` (forecast
  issues show metadata and weather runs, never forecast or meter values); accounts, addresses, second
  factors and sessions stay excluded.
- Times are Türkiye time; weather grid, runs and account stay in labelled UTC.
- Overview, plant list and Operations open without provider or mail calls, counting from the
  [health report](delivery-health-check.md): action first, then delays, waiting work and reviews.
- Operations, or a plant's own page, [renews](retrospective-values.md) past days that an earlier method
  forecast (`src/pyracast/platform_admin/forecast_renewal.py`).
- Plant lists lead with mailed plants, then those a customer can open
  (`src/pyracast/regions/customer_order.py`).
- Overview (`src/pyracast/platform_admin/first_page.py`) says whether today's customer emails left, then
  [what waits for us](company-offers.md), the faults by plant name (one row for an unreadable EPİAŞ
  answer) and what ends by itself, dated by the pace so far and left undated without one.
- A plant's page turns its [forecast delivery](forecast-email.md#settings) off at midnight and on at once; an
  accepted offer covering later days refuses the end. It leads to the page of its last forecast email
  (`src/pyracast/platform_admin/last_mail_day.py`); the workspace's page gives several plants a trial.
- An approved plant of an internal workspace can be
  [emptied](plant-trash-and-restore.md#emptying-a-test-plant).
- Emails writes one email per company with chosen recipients in To, Cc and Bcc: a text, a plant's
  hourly error beside its first KGÜP ([email-transport](email-transport.md#emails-to-companies)) or an
  [offer](company-offers.md) to one company. Several companies get one email each: their plant's comparison,
  sent only after each was opened, or one text naming no customer.
- "Which company first?" lists the plants whose comparison may go to a stranger, largest lead first.

## Weather grid review
- `/admin/weather-grid/` counts occurrences apart from distinct series. For fixed leads, the
  first hour starts the window and run time is unknown.
- A changed height stays open until a platform administrator records a reason for that exact pair; a cell
  that only moved asks for none. Disposition, actor and time are permanent. A support visit closes these pages to its operator.
- `pyracast inspect_weather_grid_changes --json` reads transitions.

## Changing settings and workspaces
- Outside support visits, confirmed operators toggle workspaces between ordinary and internal
  (revision-checked and logged). Internal work uses spare capacity and appears apart from ordinary alarms.
- Forecast emails on an ordinary workspace's page turns on the daily email of ticked plants
  (`src/pyracast/platform_admin/firm_mail.py`), each saved as on its settings page.
- Approval and location review show initial calls and extra earlier weather at the requested point;
  an internal plant buys none. Settings retries [earlier history](weather-extensions.md).
- Workspace, account, incident and point actions write admin history. Settings
  takes verified terms, opening balances or exposure estimates and resolves incidents with dated
  evidence; stale forms never clear new refusals. Plant changes leave [audit events](audit-trail.md).
- Only platform administrators may confirm a plant code failing just its check character; history records
  it. The console handles that confirmation, lookup
  retries, disconnects and held-code removal for any plant; resolving review reasons, picking ambiguous
  candidates, rechecking held codes (retiring open proposals for other codes) and rechecking enabled codes
  (blocked by open non-platform proposals for another code; platform proposals retire) require a current
  approved configuration. Ordinary code changes and withdrawing another code's proposal on an approved plant
  use an editing support visit ([support-visit](support-visit.md)).
- Of a plant that nobody outside Pyracast sees, we ask neither what its plan measures nor, when files feed
  it, for an EPİAŞ connection. The plan counts as net export, stored without a person, until somebody sees the
  plant or a person answers.
- Production data shows paused settlement reads, contradictions and only this plant's connection. A registration in review names another
  workspace running its code only while nobody outside Pyracast sees it.
  “Reconnection pending” means a restored plant's connection awaits checks. Outside support visits, verify pairs
  against both directories; mismatches refresh choices and keep the hold. After workspace code removal, verification closes the hold without
  reconnecting only if current revision evidence matches
  ([plant-onboarding-and-approval](plant-onboarding-and-approval.md),
  [plant-trash-and-restore](plant-trash-and-restore.md)).
