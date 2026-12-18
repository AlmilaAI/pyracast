# Platform console

The Django console under `/admin/` (`src/pyracast/platform_admin`) lets platform admins review plants/workspaces, change settings and read records.

## Entering the console
- Only active staff superusers with a live second factor enter, checked every request, so demotion applies immediately ([proof windows](../ARCHITECTURE.md#authentication-and-sessions)).
- Operations shows official unit collections, subscribers and open incidents. Stop, Reopen and Check again require fresh confirmation (else confirming without state change) and log actions. Stop/Reopen need a reason and displayed revision; Stop needs zero subscribers. Rechecking a stopped unit keeps daily collection stopped; returning subscribers reopen it automatically. Plant schedules show active capacity refusals.
- Mount every view via `pyracast.platform_admin.site.PlatformAdminSite` (proof check for reads, reauthentication for writes); operations recheck role, not factor.
- No sign-in form exists; `src/pyracast/api/session.py`'s admin flag must match this gate, else `/admin/` and `/app/` redirect-loop.

## Market collection
- Operations shows shared meter feeds, active subscriptions, coverage gaps, scheduled checks and incidents with request outcome and HTTP status. Check again queues one check per affected period; pending requests or one in the last hour prevent duplicates.
- Stop needs zero active subscriptions, preserves history/incidents and leaves other feeds, plans and email untouched. Reopen resumes collection. Both require displayed version and a reason <=500 chars. All three need recent confirmation, audit public identity and are unavailable during support visits.

## Records and pages
- Record lists are read-only for models registered in `src/pyracast/platform_admin/records.py`; accounts, addresses, second factors, sessions and provider keys stay excluded.
- Lists accept declared filters only; plant-location models need trash filters to hide trashed rows.
- Overview, plant list and operations only read (no provider/mail calls), counting from [health report](delivery-health-check.md).

## Weather grid review
- Operations links to `/admin/weather-grid/` even with zero open changes. Counts separate occurrences from distinct series. Detail pages compare both stored versions; for fixed leads, the first hour starts the window and run time is unknown. Plant links show current rounded-point matches, not past use.
- Occurrences stay open until an admin records a reason for that exact pair; disposition, actor and time are permanent. Deactivating a reviewer keeps username visible; erased accounts show “Support”. Support visits block all operator sessions from reading/writing these pages.
- Run `pyracast inspect_weather_grid_changes --json` for read-only transition inspection. Date filters apply to later UTC initialisation. Current neighbours may differ after late inserts; the archive cannot establish upstream reconstruction.

## Changing settings and workspaces
- Outside support visits, confirmed operators toggle workspaces between ordinary/internal (revision-checked, logged). Internal work uses spare capacity and appears separately from ordinary alarms in Operations. Overview counts shared plants once by market code, or registered place if uncoded; different codes at one place stay distinct.
- Forms carry build-time values and refuse saves on concurrent change.
- Approval and location review show initial calls and extra earlier weather at the requested point; reload if the signed estimate no longer covers work. Preparation separates earlier days. Settings shows shared stops and lets admins retry [earlier history](weather-extensions.md) independently.
- Workspace, account, incident and point actions write admin history. In Settings, admins review spending/remaining weight, record verified terms, opening balances or exposure estimates, and resolve incidents with dated evidence; stale forms never clear new refusals, and point retries need restored access. Plant pages show local coverage/weight estimates; plant changes leave [audit events](audit-trail.md).
- Only admins may confirm a plant code whose sole fault is its check character (waiving no other rule, logged). The console handles that confirmation, lookup retries, disconnects and held-code removal for any plant; resolving review reasons, picking ambiguous candidates, rechecking held codes (retiring open proposals for other codes) and rechecking enabled codes (blocked by open non-platform proposals for another code; platform proposals retire) require a current approved configuration. Ordinary code changes and withdrawing another code's proposal on approved plants use an editing support visit ([support-visit](support-visit.md)).
- Approval forms identify connected meters or qualifying proposals by code, registered name, real-time/settlement IDs, with connection revision or customer confirmation; production data and approval summaries list pending replacements separately.
- Production data shows paused settlement reads and contradiction IDs/times. Outside support visits, verify pairs against both directories; mismatches refresh choices and keep the hold. Console shows active checks/errors. Restoring a plant reserves its code while automatic reconnection awaits operator verification of both IDs: confirmation resumes the meter, replacement starts a new period. After workspace code removal, verification closes the hold without reconnecting; new workspace requests for that code stay and verified activation closes the hold.
- Production data links to a read-only holder check for local proposals/current codes (including held/binned plants); approval summaries never identify another plant. Support visits remove that check and console connection actions across all operator sessions.
- Plant review displays Licence/sales rows, regulatory warnings, derived 10-year unlicensed phase, consumption sites and workspace market participant details; admins record documentary regime evidence and correct unlicensed grid levels there.
