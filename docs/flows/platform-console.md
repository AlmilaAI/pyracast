# Platform console

The Django console under `/admin/` where platform administrators review plants and workspaces, change
platform settings and read records; it lives in `src/pyracast/platform_admin`.

## Entering the console
- Only an active staff superuser with a live second factor enters, checked on every request, so a demotion
  applies on the next click ([proof windows](../ARCHITECTURE.md#authentication-and-sessions)).
- Mount every view through `pyracast.platform_admin.site.PlatformAdminSite`: it adds the proof check for
  reading and the reauthentication for writes. Operations behind a view recheck the role, not the factor.
- The console has no sign-in form. The app's admin flag in `src/pyracast/api/session.py` must follow the
  gate's rule, or `/admin/` and `/app/` redirect to each other.

## Records and pages
- Record lists are read-only and show only models registered in `src/pyracast/platform_admin/records.py`;
  accounts, addresses, second factors, sessions and provider keys stay out. Register a model on purpose.
- Lists accept only declared filters. A model under a plant location needs its trash filter there, or rows
  of a trashed plant appear.
- The overview, plant list and operations pages only read, without provider or mail calls; their counts
  come from the [health report](delivery-health-check.md).

## Weather grid review
- Operations links to `/admin/weather-grid/` even with zero open changes. Counts separate
  occurrences from distinct series. Detail pages compare both stored versions; for a fixed lead, the
  first hour starts the window and model run time is unknown. Plant links show current matches at
  the rounded point, not past use.
- Occurrences stay open until a platform administrator records a reason for that exact pair;
  disposition, actor and time are permanent. Deactivating a reviewer keeps their username visible;
  erased accounts display as “Support”. Support visits block all of that operator's sessions from
  reading or writing these pages.
- Run `pyracast inspect_weather_grid_changes --json` to inspect retained transitions without making
  requests. Date filters apply to the later initialisation in UTC. Current neighbours can differ from
  recorded pairs after a late insert. The archive cannot establish upstream reconstruction.

## Changing settings and workspaces
- Outside a support visit, a confirmed operator toggles workspaces between ordinary and internal
  (revision-checked and logged). Internal work uses spare capacity and appears separately from
  ordinary alarms in Operations. Overview counts shared plants once by market code, or registered
  place if uncoded; different codes at one place stay distinct.
- A form carries the value it was built from; the save is refused when someone changed it meanwhile.
- Approval and location review show initial calls and extra earlier weather at the requested point;
  reload if the signed estimate no longer covers the work. Preparation separates earlier days.
  Settings shows shared stops and lets platform administrators retry [earlier history](weather-extensions.md)
  independently.
- Workspace, account, incident and point actions write admin history. In Settings, platform administrators
  review spending and remaining weight, record verified terms, opening balances or exposure
  estimates, and resolve specific incidents with dated evidence; stale forms never clear new
  refusals, and point retries need restored access. Plant pages show local coverage and weight
  estimates; plant changes leave [audit events](audit-trail.md).
- Only platform administrators may confirm a plant code whose sole fault is its check character
  (some registry codes fail it), waiving no other rule and recording it in history. The console
  handles that confirmation, lookup retries, disconnects and held-code removal for any plant;
  resolving review reasons, picking ambiguous candidates, rechecking held codes (retiring open
  proposals for other codes) and rechecking enabled codes (blocked by open non-platform proposals
  for another code; platform proposals retire) require a current approved configuration. Ordinary code
  changes and withdrawing another code's proposal on an approved plant use an editing support visit
  ([support-visit](support-visit.md)).
- Approval forms identify connected meters or qualifying proposals by code, registered name,
  real-time and settlement IDs, with connection revision or customer confirmation; production data
  and approval summaries list pending replacements separately.
- Production data shows paused settlement reads and contradiction IDs/times. Outside a support
  visit, verify pairs against both directories; mismatches refresh choices and keep the hold. The
  console shows active checks and errors. Restoring a plant marks its code for local reconnection
  while automatic reconnection awaits operator verification of both IDs: confirmation resumes the
  meter, replacement starts a new period. After workspace code removal, verification closes the
  hold without reconnecting only if current revision evidence matches; otherwise the connection history
  is incomplete and may need a repair before the plant can be reconnected. A new workspace request for
  that code stays and its verified activation closes the hold.
- Production data and approval summaries show only this plant's connection. “Reconnection pending”
  means the previously enabled connection awaits checks after restoration. Support visits remove
  console connection and reconnection actions across all operator sessions.
- Plant review displays Licence and sales rows, regulatory warnings, derived 10-year unlicensed
  phase, consumption sites and workspace market participant details; platform administrators record
  documentary regime evidence and correct unlicensed grid levels there.
