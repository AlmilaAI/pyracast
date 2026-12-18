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

## Market collection
- Operations shows shared meter feeds, active subscriptions, coverage gaps, scheduled checks and
  incidents with the request outcome and any HTTP status. Check again queues one check per
  affected period. A pending request or a request
  in the last hour prevents duplicates.
- Stop needs zero active subscriptions. It preserves history and incidents and leaves other feeds,
  plans and email alone. Reopen resumes collection. Both actions require the displayed version
  and a reason of up to 500 characters. All three actions require recent confirmation, record the
  public identity in the audit log and are unavailable during support visits.

## Records and pages
- Record lists are read-only and show only models registered in `src/pyracast/platform_admin/records.py`;
  accounts, addresses, second factors, sessions and provider keys stay out. Register a model on purpose.
- Lists accept only declared filters. A model under a plant location needs its trash filter there, or rows
  of a trashed plant appear.
- The overview, plant list and operations pages only read, without provider or mail calls; their counts
  come from the [health report](delivery-health-check.md).

## Changing settings and workspaces
- A form carries the value it was built from; the save is refused when someone changed it meanwhile.
- Creating or renaming a workspace, changing a platform limit and retrying weather access or a stopped point write the
  admin history. Settings shows only points needing attention. A stale retry cannot clear a later stop.
  Plant pages show local coverage. Plant changes leave [audit events](audit-trail.md).
- Only the platform administrator may confirm a new plant code whose only fault is its check character, because a
  few codes in the official registry fail that check; it waives no other rule and the plant's history records it.
  The console offers that confirmation, retrying failed lookups, disconnecting and removing a held code for any
  plant, pending or approved; resolving review reasons, choosing ambiguous candidates, checking a held code again
  (retiring any open proposal of another code) and checking an enabled code again (blocked while a non-platform
  proposal of another code is open; an open platform-origin proposal is retired) require a current approved
  configuration. Ordinary code changes and withdrawing another code's proposal on an approved plant go through an
  editing support visit ([support-visit](support-visit.md)).
- Both approval forms identify the connected meter or qualifying proposal by code, registered name,
  real-time and settlement IDs. A connection includes its revision. A proposal shows whether the customer
  confirmed it. Production data and the approval summary list a pending replacement separately.
- Production data shows paused settlement reads and the recorded IDs and times for a contradiction.
  Outside a support visit, verify a pair against both directories; a mismatch refreshes choices and
  keeps the hold. The console shows checks in progress and verification errors. Restoring a plant
  reserves its code, while automatic reconnection waits for operator verification of both identities.
  Confirmation resumes the same meter; replacement starts a new period. After workspace code removal,
  verification closes the hold without reconnecting; a new workspace request for that code stays in
  place and its verified activation closes the hold.
- Production data links to a separate read-only holder check for the local proposal or current code.
  It includes held and binned plants. Approval summaries never identify another plant. During a support
  visit all sessions of that operator lose the check and console connection actions.
- The plant review page displays the plant's Licence and sales rows, regulatory warnings, derived 10-year
  unlicensed purchase phase, consumption sites and workspace market participant details. Platform administrators
  record documentary regime evidence and correct an unlicensed plant's grid level directly from the review page.
