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
- Operations links to `/admin/weather-grid/` even when all changes have been reviewed. Counts distinguish
  occurrences from distinct series. The detail page compares the two stored versions. For a fixed lead,
  the first hour starts the stored window. The model run time is unknown. Plant links show current
  matches at the rounded request point, which cannot establish past use.
- Each occurrence stays open until a platform administrator records a reason against that exact pair.
  The disposition, actor and time are permanent. Deactivating a reviewer keeps their username visible.
  Erasing the account changes the displayed name to “Support”. During a support visit all sessions of
  that operator lose read and write access to these pages.
- Run `pyracast inspect_weather_grid_changes --json` to inspect retained transitions without making
  requests. Date filters apply to the later initialisation in UTC. Current neighbours can differ from
  recorded pairs after a late insert. The archive cannot establish upstream reconstruction.

## Changing settings and workspaces
- Outside a support visit, a confirmed operator can change a workspace between ordinary and internal.
  The change is revision-checked and logged. Internal work uses spare capacity. Operations shows
  it separately from ordinary alarms. The overview counts a shared plant once by market code,
  falling back to its registered place when uncoded. Different codes at one place remain distinct.
- A form carries the value it was built from; the save is refused when someone changed it meanwhile.
- Approval and location review show the initial calls and any additional earlier weather at
  the requested point. Reload the review if the signed estimate no longer covers the work.
  Preparation shows earlier days separately. Settings shows shared stops and allows a platform
  administrator to retry [earlier history](weather-extensions.md) independently.
- Workspace changes, account edits, incident resolutions and point retries write admin history.
  In Settings a platform administrator checks spending and remaining weight, records verified terms,
  opening balances or an exposure estimate, and resolves a specific incident with dated evidence.
  A stale form cannot clear a new refusal. Retrying a stopped point requires restored access.
  Plant pages show local coverage and estimated request weight. Plant changes leave [audit events](audit-trail.md).
- Only the platform administrator may confirm a new plant code whose only fault is its check character, because a
  few codes in the official registry fail that check; it waives no other rule and the plant's history records it.
  The console offers that confirmation, retrying failed lookups, disconnecting and removing a held code for any
  plant, pending or approved; resolving review reasons, choosing ambiguous candidates, checking a held code again
  (retiring any open proposal of another code) and checking an enabled code again (blocked while a non-platform
  proposal of another code is open; an open platform-origin proposal is retired) require a current approved
  configuration. Ordinary code changes and withdrawing another code's proposal on an approved plant go through an
  editing support visit ([support-visit](support-visit.md)).
- Production data links to a separate read-only holder check for the local proposal or current code.
  It includes held and binned plants. Approval summaries never identify another plant. During a support
  visit all sessions of that operator lose the check and console connection actions.
- The plant review page displays the plant's Licence and sales rows, regulatory warnings, derived 10-year
  unlicensed purchase phase, consumption sites and workspace market participant details. Platform administrators
  record documentary regime evidence and correct an unlicensed plant's grid level directly from the review page.
