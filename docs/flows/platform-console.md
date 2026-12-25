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
- It shows official unit collections and shared meter feeds with their subscriptions, gaps, checks and
  incidents; plant schedules show active capacity refusals.
- Stop, Reopen and Check again are logged under the public identity and unavailable during support visits.
  Stop and Reopen need a reason and the displayed version; Stop needs zero active subscriptions and keeps history, incidents, other feeds, plans and email.
- Rechecking a stopped unit keeps it stopped; returning subscribers reopen it.

## Records and pages
- Record lists are read-only for models in `src/pyracast/platform_admin/records.py` (forecast
  issues show metadata and weather runs, never forecast or meter values); accounts, addresses, second
  factors, sessions and the former weather provider's rows stay excluded.
- Plant-location lists need trash filters to hide trashed rows.
- Times are Türkiye time; weather grid, runs and account stay in labelled UTC.
- Overview, plant list and Operations open without provider or mail calls, counting from the
  [health report](delivery-health-check.md): action first, then delays, waiting work and reviews.
  Operations lists production imports without file names or contents.
- Plant lists lead with mailed plants, then those a customer can open
  (`src/pyracast/regions/customer_order.py`).
- Overview names a mailed plant's old production file, without alarm.
- Overview begins with [what waits for us](company-offers.md) and the plants we send a forecast without
  an accepted offer.
- A plant's page turns its [forecast delivery](forecast-email.md#settings) off at midnight and on at once; an
  accepted offer covering later days refuses the end. A plant that reaches only ourselves offers no button.
- An approved plant of an internal workspace can be
  [emptied](plant-trash-and-restore.md#emptying-a-test-plant).
- Emails writes to chosen people: an own text, a plant's hourly error beside its first KGÜP
  ([email-transport](email-transport.md#emails-to-companies)) or an [offer](company-offers.md) to one person.
  Several companies get one email per person: their plant's comparison, once each was opened,
  or one text naming no customer.
- "Which company first?" lists the plants whose comparison may go to a stranger, largest lead first, then the
  others.

## Weather grid review
- `/admin/weather-grid/` counts occurrences apart from distinct series. For fixed leads, the
  first hour starts the window and run time is unknown.
- Occurrences stay open until a platform administrator records a reason for that exact pair;
  disposition, actor and time are permanent. A support visit closes these pages to its operator.
- `pyracast inspect_weather_grid_changes --json` reads transitions.

## Changing settings and workspaces
- Outside support visits, confirmed operators toggle workspaces between ordinary and internal
  (revision-checked and logged). Internal work uses spare capacity and appears apart from ordinary alarms.
- Forecast emails on an ordinary workspace's page turns on the daily email of ticked plants
  (`src/pyracast/platform_admin/firm_mail.py`), each saved as on its settings page.
- Forms carry build-time values and refuse saves on concurrent change.
- Approval and location review show initial calls and extra earlier weather at the requested point;
  an internal plant buys none.
  Settings shows shared stops and retries [earlier history](weather-extensions.md).
- Workspace, account, incident and point actions write admin history. Settings
  takes verified terms, opening balances or exposure estimates and resolves incidents with dated
  evidence. Plant changes leave [audit events](audit-trail.md).
- Only platform administrators may confirm a plant code failing only its check character (some registry codes
  do), waiving no other rule; history records it. The console handles that confirmation, lookup
  retries, disconnects and held-code removal for any plant; resolving review reasons, picking ambiguous
  candidates, rechecking held codes (retiring open proposals for other codes) and rechecking enabled codes
  (blocked by open non-platform proposals for another code; platform proposals retire) require a current
  approved configuration. Ordinary code changes and withdrawing another code's proposal on an approved plant
  use an editing support visit ([support-visit](support-visit.md)).
- Production data shows paused settlement reads, contradictions and only this plant's connection. A registration in review names another
  workspace running its code only while nobody outside Pyracast sees it; this decides nothing: codes are public.
  “Reconnection pending” means a restored plant's connection awaits checks. Outside support visits, verify pairs
  against both directories; mismatches refresh choices and keep the hold. After workspace code removal, verification closes the hold without
  reconnecting only if current revision evidence matches
  ([plant-onboarding-and-approval](plant-onboarding-and-approval.md),
  [plant-trash-and-restore](plant-trash-and-restore.md)).
