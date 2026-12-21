# Platform console

The Django console under `/admin/` (`src/pyracast/platform_admin`) lets platform administrators
review plants and workspaces, change settings and read records.

## Entering the console
- Only an active staff superuser with a live second factor enters, checked on every request, so a
  demotion applies on the next click ([proof windows](../ARCHITECTURE.md#authentication-and-sessions)).
- Operations shows official unit collections, subscribers and open incidents. Stop, Reopen and Check
  again require fresh confirmation (otherwise showing confirmation without changing state) and log
  each action. Stop and Reopen need a reason and the displayed revision; Stop needs zero
  subscribers. Rechecking a stopped unit keeps daily collection stopped; returning subscribers
  reopen it automatically. Plant schedules show active capacity refusals.
- Mount every view through `pyracast.platform_admin.site.PlatformAdminSite` (proof check for reads,
  reauthentication for writes); underlying operations recheck role, not factor.
- No sign-in form exists; the admin flag in `src/pyracast/api/session.py` must match this gate, or
  `/admin/` and `/app/` redirect to each other.

## Market collection
- Operations shows shared meter feeds, active subscriptions, coverage gaps, scheduled checks and
  incidents with request outcome and HTTP status. Check again queues one check per affected period;
  a pending request or one in the last hour prevents duplicates.
- Stop needs zero active subscriptions, preserves history and incidents, and leaves other feeds,
  plans and email untouched. Reopen resumes collection. Both require the displayed version and a
  reason of up to 500 characters. All three need recent confirmation, audit public identity and are
  unavailable during support visits.

## Records and pages
- Record lists are read-only for models in `src/pyracast/platform_admin/records.py` (including
  `MethodIssue`, `MethodIssueVersion` and `MethodIssueRefusal`: metadata and weather runs only, never
  forecast or meter values); accounts, addresses, second factors, sessions and provider keys stay excluded.
- Lists accept declared filters only; plant-location models need trash filters to hide trashed rows.
- Overview, plant list and operations are read-only without provider or mail calls, counting from
  the [health report](delivery-health-check.md); Operations lists production imports without file names or
  contents and Forecast updates for eligible workspaces (due, exhausted, refused, oldest due and reasons).

## Weather grid review
- Operations links to `/admin/weather-grid/` even with zero open changes. Counts separate
  occurrences from distinct series. Detail pages compare both stored versions; for fixed leads, the
  first hour starts the window and run time is unknown. Plant links show current rounded-point
  matches, not past use.
- Occurrences stay open until a platform administrator records a reason for that exact pair;
  disposition, actor and time are permanent. Deactivating a reviewer keeps their username visible;
  erased accounts show “Support”. Support visits block that operator's sessions from reading or
  writing these pages.
- Run `pyracast inspect_weather_grid_changes --json` for read-only transition inspection. Date
  filters apply to the later UTC initialisation. Current neighbours may differ after late inserts;
  the archive cannot establish upstream reconstruction.

## Changing settings and workspaces
- Outside support visits, confirmed operators toggle workspaces between ordinary and internal
  (revision-checked and logged). Internal work uses spare capacity and appears separately from
  ordinary alarms in Operations. Overview counts shared plants once by market code, or by registered
  place if uncoded; different codes at one place stay distinct.
- Forms carry build-time values and refuse saves on concurrent change.
- Approval and location review show initial calls and extra earlier weather at the requested point;
  reload if the signed estimate no longer covers the work. Preparation separates earlier days.
  Settings shows shared stops and lets platform administrators retry
  [earlier history](weather-extensions.md) independently.
- Workspace, account, incident and point actions write admin history. In Settings, platform
  administrators review spending and remaining weight, record verified terms, opening balances or
  exposure estimates, and resolve incidents with dated evidence; stale forms never clear new
  refusals, and point retries need restored access. Plant pages show local coverage and weight
  estimates; plant changes leave [audit events](audit-trail.md).
- Only platform administrators may confirm a plant code failing only its check character (some
  registry codes fail it), waiving no other rule and recording it in history. The console handles that confirmation, lookup retries, disconnects and held-code removal for any plant;
  resolving review reasons, picking ambiguous candidates, rechecking held codes (retiring open
  proposals for other codes) and rechecking enabled codes (blocked by open non-platform proposals
  for another code; platform proposals retire) require a current approved configuration. Ordinary code
  changes and withdrawing another code's proposal on an approved plant use an editing support visit
  ([support-visit](support-visit.md)).
- Production data shows paused settlement reads, contradiction IDs and times, and only this plant's
  connection; approval summaries never identify another plant. “Reconnection pending” means the
  prior enabled connection awaits checks after restoration. Outside support visits, verify pairs
  against both directories; mismatches refresh choices and keep the hold, while the console shows
  active checks and errors. After workspace code removal, verification closes the hold without
  reconnecting only if current revision evidence matches; otherwise history is incomplete and may
  need repair before reconnecting. Support visits remove console connection and reconnection actions
  across that operator's sessions. Approval and restore rules live in [plant-onboarding-and-approval](plant-onboarding-and-approval.md) and
  [plant-trash-and-restore](plant-trash-and-restore.md).
