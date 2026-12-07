# Past-day forecast calculations

Past-day calculations use the 05:40 UTC morning reference (08:40 Istanbul) on the day before
each target date. A successful calculation stores one retrospective issue for the
target day, with the actual calculation time. Live forecasts, publication and delivery continue
to use live issues.

## Entry points

- The plant review page links to **Generation estimates for past days** when the plant has eligible days or
  saved requests. `/admin/plants/{region_id}/retrospective/` renders the page and accepts the
  confirmed start. `/admin/plants/{region_id}/retrospective/progress/` reads the progress fragment.
  `/admin/plants/{region_id}/retrospective/preview/` reads the selection size.
- `start_retrospective` records a request from an active platform administrator and creates its
  units in one transaction. The caller supplies the facts and capacity revisions it reviewed. The request retains both revisions for calculation.
- Background admission considers past-day calculations after recent weather, initial production and older weather. A running lease or fresh publication reserves the worker. Equal-priority plants rotate by last admitted claim. The
  `compute_retrospective_unit` actor calls `deliver_retrospective_unit` to claim and compute it.
- `retrospective_page` reads the selection, default dates and other requests.
  `run_snapshot` reads a selected run's state, counts, reference times and failure ranges.
  The page and preview each read the plant, latest facts and period once in a read-only snapshot.
  `selection_preview` uses that selection to count work and saved keys by the start's key rules.
- An active platform administrator can run
  `pyracast forecast_method_status --username USER --plant-id ID --retrospective trial --from YYYY-MM-DD --to YYYY-MM-DD`.
  Use `stored` to replay saved issues and verify input digests, or to read a finished unit's
  refusal. Each mode prints one canonical JSON line per day and update time, in that order.
  The only accepted `--time` is the period's morning reference in plant time. It is also the
  default. Trial uses the current time as its input vintage. Both modes are read-only and read
  the plant in the snapshot they compute from. A new calculation needs forecast details recorded
  in the plant's current 0.01-degree cell; stored reads keep the same period limits without it.
  Stored output includes an entry with null status for an untouched slot.

## Sequence

```mermaid
sequenceDiagram
    actor A as Platform administrator
    participant R as Retrospective functions
    participant P as PostgreSQL
    participant D as Dispatcher
    participant C as Shared worker
    participant S as forecast_method_status
    A->>R: Start with the reviewed facts and capacity revisions
    R->>P: Lock tenant, region and plant. Check facts, period and days.<br/>Save request and units in one transaction.
    D->>P: Reserve one due unit while quiet
    D-->>C: Send the unit id after commit
    C->>R: Deliver one unit
    R->>P: Take the publication lock, recheck live priority and clear the reservation when live work waits
    R->>P: When quiet, lock tenant, region, plant, unit and request in order and take a lease
    R->>P: Read stored weather, meter and outages as of request creation
    R->>R: Compute the target day using only stored inputs
    R->>P: Relock and verify the lease. Save one retrospective MethodIssue or a refusal.<br/>Finish the request with its last unit.
    A->>S: Run trial or stored
    S->>P: Validate slots and read inputs, saved issues or refusals in a read snapshot
    S->>S: Compute trial values or replay saved issues in the snapshot
```

## Data

| Table | Use |
| --- | --- |
| `method_forecasts_retrospectiverequest` | Plant, pinned facts and capacity revisions, actor, dates, update times, creation vintage and completion. One open request per plant. |
| `method_forecasts_retrospectiveunit` | A target day and slot, dispatch reservation timestamp, lease, attempt count, outcome and refusal reason. |
| `plants_methodissue` | Immutable successful values, hourly calculation stages and recorded inputs, under the shared plant, version, slot and day key. |

## Authorization

The [console gate](admin-console-access.md) requires an active platform administrator, proof by an
authenticator in the last hour for every read and confirmation in the last 300 seconds to start.
The start operation and command recheck the platform role. The dispatcher and worker pick up stored
requests, and the administrator can see phase and queue health in Operations.

## Console

The plant address opens its running calculation or, when there is none, the newest one.
An address with a request id keeps that calculation selected and links back to the running one
when applicable. The page lists up to ten other calculations.

The card shows one state at the sampled time. A finished request takes precedence, followed by a
unit with a valid lease, plant approval, live work, another request with a lease or the first due
unit, and a retry due later. Waiting can show the next due unit. The bar counts work completed
and excludes keys saved at creation. The card estimates time left from recent calculated and
refused finishes when the run is calculating or paused in a protected update window without other
live work. A retry of this run scheduled at or after the estimated finish hides the estimate.
Runs with work show at least one minute of elapsed time. Runs saved in full at creation show the
finish time alone.
Displayed reference times come from the stored slots in the plant's current time zone.

Failures appear by reason, with consecutive dates combined at each reference time. The page
can expand one reason's ranges and open the full results list, 50 newest-first rows per page.
Expanding a reason keeps the list open at its current page. The refresh fragment carries that list
state in its links and reads only the card and failures.

When there is work left and no run is open, the form selects the whole period, or the newest range
that fits the cap and ends on a day with a missing key. The form has no time choice: it shows the
previous day's morning update time in plant time as read-only text.
Changing a date clears the stable size status and disables Start until the preview settles.
The preview updates that same status element with work, saved keys and previous refusals. If it
fails, the empty status stays and Start is available. The confirmed start revalidates the selection
and facts and capacity revisions, and a refused submission keeps the selection preview. The address keeps the
selection through language changes, confirmation and a busy response.

The open card refreshes every ten seconds while visible. Pausing shows the last update time in
place of the activity, estimate or reconnecting line. Resuming fetches at once. Announcements cover
sustained state changes, progress milestones, coalesced failures and update loss and recovery.
The counts and failures stay visible after a failed refresh. Requests retry after 20, 40 and
80 seconds, or immediately when the connection or tab visibility returns. After three automatic
retries the card offers a manual refresh. An expired proof or closed session stops updates and
links back through the appropriate sign-in step.

A finished fragment starts a fresh retry sequence for the full page. When that read succeeds,
the console updates the results, form, history and authenticator notice in place.

## Failure paths

| Condition | Result |
| --- | --- |
| Stale facts or capacity revision, or a request already open at start | Refuse with a conflict. |
| No eligible period, dates outside it or a reversed range at start | Refuse with a date-out-of-range error. |
| An explicit time other than the single morning reference, or more than 1,000 days at start | Refuse with an invalid-request error. |
| Busy plant at start | Fail immediately on lock contention. |
| Missing or inactive plant at start | Refuse with a not-found error. |
| The console address names an unknown request or one for another plant | Return 404. |
| Existing issue holds the key | Complete the unit as `already_there`. |
| Calculation refuses a unit | Record the reason on the unit and leave the issue table untouched. |
| Transient failure | Allow up to three attempts, then complete the unit with `attempts_exhausted`. |
| Lease lost before completion | Leave data untouched. |
| Plant trashed, region not approved or request closed at claim or completion | Leave data untouched. |
| Location revision changed between claim and completion | Store nothing and make the unit due again at once without spending an attempt. |
| Live work becomes due or an update window opens before claim | Clear the reservation and leave the unit eligible without spending an attempt. |
| Publication fails or the unit is never claimed | The reservation expires and a quiet cycle can send the unit again. |
| Command run by a user without active platform administrator access, or plant missing or inactive | Exit with code 2. |
| Missing required dates, dates outside the period or reversed, invalid times, or too many days in the command | Exit with code 2. |
| Retrospective mode combined with input export, or date or time options used without retrospective mode | Exit with code 2. |
| Trial has no method facts | Exit with code 2. |

## Rules and invariants

- The plant needs a current tracking configuration, a current approval and a qualified zone.
  The approved binding must have its first forecast collection job. The period starts on the later of 2026-04-04 and 60 days after the
  recorded history start. It ends by yesterday, before the first day with a live issued forecast
  made strictly before its cutoff.
  The previous day's morning reference must be strictly before the first live method job,
  or before the latest facts revision if no job exists. The first eligible day is at least 60 days after the later of the facts history start and the earliest capacity row.
- New requests store one unit per date for up to 1,000 dates. Requests already in progress use
  their stored unit instants.
- The request creation time bounds stored weather acquisitions and meter and outage evidence.
  Target weather uses the same gate runs and fallbacks as a live issue, with the usual publication
  lags for each model. The unit never contacts a provider. It uses meter readings known at request
  creation, preferring manual entries, then settlement, then real-time values. It applies outages
  with a stated remaining capacity as known at request creation and uses hours ending by local
  midnight at the start of the slot day. This includes data through two days before the target.
- The unit uses the pinned facts and the newest configuration available by the slot and known at
  request creation. If that configuration is missing, it uses the earliest one available when
  the request started and records `configuration_assumed`. The site is the approved region
  location at run time and sets the cutoff at first daylight or local midnight when there is
  no daylight.
- Claim takes a lease on a due unit or reclaims an expired lease. Completion requires the same
  lease token and an unexpired lease.
- Each plant can have one open request. The last unit and its request finish in the same
  transaction. A request with no work left at creation is finished immediately.
- The plant, version, slot and target-day key can hold a live or a retrospective row. The
  console shows progress, outcomes and reasons.
- The customer day forecast calls `retrospective_days` for a past Automatic read without a chosen
  issue. The selector returns the newest paid, issued `open-blend-v2` retrospective row by slot,
  issue time and ID for each requested day strictly before the first qualifying live day.
  That boundary is the earliest date of a live issue with the same version, mode and status, made
  strictly before its cutoff. With no qualifying live issue the boundary is plant-local today.
- The estimate is visible on the Forecast day view and its own CSV. Comparison includes past
  estimates in the forecast figures and offers all their eligible slots under the regular
  update-time control. The chosen slot is available as `forecast_slot_at`. Comparison shows
  issue timestamps for live publications. Email, the days response and offline copies use live
  issues.

## Running in the background

- `due_units` selects due pending or retry units and running units with expired leases from open
  requests on active, approved plants. Requests go oldest first, ties by request id. Within
  a request the newest target day and latest update time go first, ties by unit id.
- Retrospective runs last, after calibration and metering create due live jobs. Dispatch returns
  zero immediately if the transaction-scoped publication lock is busy. With the lock held, it
  locks the selected unit and samples the clock for the quiet check and `dispatched_at`. It checks
  PostgreSQL alone and sends at most one id per cycle, after commit.
- A held unit lease or a reservation less than five minutes old keeps another unit from being
  sent. Claim clears the reservation on yield, lease or completion. A completed unit cannot
  hold a reservation. Expiry allows redelivery.
- Live work has priority when a method slot, a collection job on the forecasts endpoint,
  an EPIAS collection job or a calibration run has a held lease or is eligible for publication.
  Dispatch and claim use the live selections at the current time and one unit's longest run
  ahead. Checking both times preserves priority for due EPIAS jobs whose retry window closes
  before the lookahead ends. A due method slot keeps priority while waiting for its Solcast
  collection.
- The fixed quiet window is 05:30 through 06:10 UTC, including both boundaries, even when
  there are no plants. Catch-ups use the live work lookahead and have no fixed quiet window.
  An admitted unit finishes on its existing lease.
- The worker takes the publication lock before checking live priority and whether another
  unit has a held lease or a current reservation. If either check blocks admission, it clears
  its own reservation and yields without spending an attempt. After locking the plant and unit,
  the worker reads the clock again. If the quiet window has started, it clears the reservation
  and yields without taking a lease or spending an attempt. A later quiet cycle can send a
  yielded unit again. The shared worker uses the 210-second actor limit and the unit
  may spend up to three attempts.
- A cycle that skips publication records success with zero published. Errors and stale phase
  status appear in delivery health. Live dispatchers run independently of past-day state.
  Live work that appears after the unit starts uses the shared thread after that job ends.

## Tests

The PostgreSQL tests in `tests/test_retrospective_*.py` cover vintage and live method parity,
period and authority, state constraints, lease reclaim, retry, and the read-only command.
`tests/test_retrospective_runner.py` covers reservation and claim, update windows, live priority
and its lookahead, concurrent dispatch and claim, and the shared worker.
`tests/test_retrospective_progress.py` covers the card's state precedence, reference times and time estimate.
`tests/test_admin_retrospective.py` covers authority, confirmation, the preview, failure ranges, progress,
query cost and result paging. `web/tests/admin-retrospective-progress.spec.ts` covers pausing, recovery,
focus, completion in place and selection in the address.
