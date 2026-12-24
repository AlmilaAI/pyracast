# Platform console

The Django console under `/admin/` (`src/pyracast/platform_admin`) lets platform administrators
review plants and workspaces, change settings and read records.

## Entering the console
- Only an active staff superuser with a live second factor enters, checked on every request, so a
  demotion applies on the next click ([proof windows](../ARCHITECTURE.md#authentication-and-sessions)).
- Mount every view through `pyracast.platform_admin.site.PlatformAdminSite` (proof check for reads,
  reauthentication for writes); underlying operations recheck role, not factor.
- No sign-in form exists; the admin flag in `src/pyracast/api/session.py` must match this gate, or
  `/admin/` and `/app/` redirect to each other.

## Market collection
- It shows official unit collections, subscribers and open incidents. Stop, Reopen and Check again
  require fresh confirmation and log each action. Stop and Reopen need a reason and the displayed revision;
  Stop needs zero subscribers. Rechecking a stopped unit keeps daily collection stopped; returning subscribers
  reopen it automatically. Plant schedules show active capacity refusals.
- It shows shared meter feeds, subscriptions, gaps, scheduled checks and incidents with their outcome.
  Check again queues one check per affected period, unless one is pending or under an hour old.
- Stop needs zero active subscriptions, preserves history and incidents, and leaves other feeds, plans and
  email untouched. Both require the displayed version and a reason. All three need
  recent confirmation, audit public identity and are unavailable during support visits.

## Records and pages
- Record lists are read-only for models in `src/pyracast/platform_admin/records.py` (forecast
  issues show metadata and weather runs, never forecast or meter values); accounts, addresses, second
  factors, sessions and provider keys stay excluded.
- Lists accept declared filters only; plant-location models need trash filters to hide trashed rows.
- Times are Türkiye time; the weather grid, weather runs and weather account stay in labelled UTC.
- Overview, plant list and Operations are read-only without provider or mail calls, counting from
  the [health report](delivery-health-check.md): action first, then delays, waiting work and reviews. Operations lists production imports without file names or contents,
  open forecast updates of eligible workspaces and links to every record list.
- Emails writes to chosen people: the operator's own text, a plant's hourly error beside
  that of its first KGÜP ([email-transport](email-transport.md#emails-to-companies)), or a numbered
  [offer](company-offers.md) to one person. Several companies get one email per person: its own plant's
  comparison, sent only after each was opened as it will leave, or one text that names no customer.

## Weather grid review
- `/admin/weather-grid/` counts occurrences apart from distinct series. For fixed leads, the
  first hour starts the window and run time is unknown. Plant links show current matches, not past use.
- Occurrences stay open until a platform administrator records a reason for that exact pair;
  disposition, actor and time are permanent. Deactivating a reviewer keeps their username visible;
  erased accounts show “Support”. Support visits block that operator's sessions from reading or
  writing these pages.
- Run `pyracast inspect_weather_grid_changes --json` for read-only transition inspection. Date
  filters apply to the later UTC initialisation. Late inserts may change the neighbours.

## Changing settings and workspaces
- Outside support visits, confirmed operators toggle workspaces between ordinary and internal
  (revision-checked and logged). Internal work uses spare capacity and appears separately from
  ordinary alarms in Operations.
- Forms carry build-time values and refuse saves on concurrent change.
- Approval and location review show initial calls and extra earlier weather at the requested point;
  reload if the signed estimate no longer covers the work. Preparation separates earlier days.
  Settings shows shared stops and retries
  [earlier history](weather-extensions.md).
- Workspace, account, incident and point actions write admin history. Settings
  takes verified terms, opening balances or exposure estimates and resolves incidents with dated
  evidence; stale forms never clear new
  refusals, and point retries need restored access. Plant changes leave [audit events](audit-trail.md).
- Only platform administrators may confirm a plant code failing only its check character (some registry codes
  fail it), waiving no other rule and recording it in history. The console handles that confirmation, lookup
  retries, disconnects and held-code removal for any plant; resolving review reasons, picking ambiguous
  candidates, rechecking held codes (retiring open proposals for other codes) and rechecking enabled codes
  (blocked by open non-platform proposals for another code; platform proposals retire) require a current
  approved configuration. Ordinary code changes and withdrawing another code's proposal on an approved plant
  use an editing support visit ([support-visit](support-visit.md)).
- Production data shows paused settlement reads, contradictions and only this plant's connection; approval summaries never identify another plant. “Reconnection pending” means the
  prior enabled connection awaits checks after restoration. Outside support visits, verify pairs
  against both directories; mismatches refresh choices and keep the hold, while the console shows
  active checks and errors. After workspace code removal, verification closes the hold without
  reconnecting only if current revision evidence matches; otherwise history is incomplete and may
  need repair before reconnecting. See
  [plant-onboarding-and-approval](plant-onboarding-and-approval.md),
  [plant-trash-and-restore](plant-trash-and-restore.md).
