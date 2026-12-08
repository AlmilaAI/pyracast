# Load hosted weather history

Approving an eligible tracking plant lets the dispatcher load missing Open-Meteo history in quiet time.
The platform console shows an estimate beside Approve and tracks progress under Preparation.

## Entry points

- The plant review at `/admin/plants/<region_id>/` quotes the declaration and accepts approval or Retry. Platform Settings at `/admin/settings/` accepts the two call limits.
- The dispatcher's `reconcile` phase opens or cancels plant loads. Its `background` phase publishes a load ID to the shared retrospective queue after commit.
- The `load_weather_history` actor claims that ID and delivers a bounded slice.

## Sequence

```mermaid
sequenceDiagram
    participant C as Platform console
    participant D as Dispatcher
    participant DB as PostgreSQL
    participant W as Background worker
    participant P as Weather archive
    C->>DB: Read eligible days and held records for the estimate
    C->>DB: Approve the reviewed declaration
    D->>DB: Reconcile the plant and reserve a quiet worker slot
    D-->>W: Publish the load ID on commit
    W->>DB: Claim the load and recheck eligibility
    loop For each eligible request in the slice
        W->>DB: Commit the load and month reservations
        W->>P: Request one weather record
        W->>DB: Check the lease and record the outcome
    end
    C->>DB: Read preparation progress
```

## Planning

The plant must be active, tracking, approved at its current location revision and in a supported
time zone. Its current capacity list must cover a day on or after its declared production start.
The planning interval begins at the latest of the local day 365 days ago, the declared start, the
first day of the latest capacity list and the applicable method facts date.

Valid effective manual meter hours and EPİAŞ collection establish eligible days. A day of the
current meter period with complete readings is eligible whatever the outcome of the job that
collected it; a finished job adds no day without complete readings. Open (pending or running)
jobs of the current revision count by range: a realtime job covers its target date and a
settlement job every day of its period inside the planning interval. An enabled connection with no covered day
shows Waiting for production data. The preview and dispatcher use the same paid-mode planner and
read stored evidence without contacting providers.

For a pending change to an existing declaration, the quote uses qualifying jobs of the current
configuration at the location under review. A first declaration needs its own production evidence.
The worker reuses validated manual meter days while the plant scope, latest relevant observation
and incident revisions match. A committed change to those inputs triggers a fresh read.

History includes fixed 24-hour leads through 4 April 2026 and named runs from 2 April 2026 onward.
It retains the two-day named-run lookback, skips gaps in eligible production coverage and
deduplicates overlapping keys. When the final covered day is within the two-day named-run lookback of the containing local day, the connected window includes the current ready runs. Older evidence only supplies keys serving its covered days. Named runs become eligible at their expected publication times.
ICON and GFS publish 5 hours and 5 hours 30 minutes after initialization. AIFS and IFS publish
6 hours 30 minutes and 8 hours after initialization. History uses all four midnight runs and both
18:00 UTC ECMWF runs. Fixed 48-hour acquisitions remain available in storage.

The dispatcher cancels stale open scopes independently of the creation planner. In quiet time it
checks one new candidate per cycle in rotating plant order. An unchanged no-work result can be
reused until the next publication, deferral deadline or local day. The open load keeps its rounded
point, approval revision, dates and exact planning time. Clock advances do not replace it. Date
changes that narrow the original scope can remove its pending keys. Later loads take on newly
eligible keys. Before creating a load, the planner checks its pinned delivery list under the plant
lock. If that list is empty, it repeats the quote at the original planning instant. An empty quote
uses the ordinary no-work deadline. A persistent disagreement backs off that plant for 15 minutes.

Scope checks lock the workspace, region and plant in that order. The workspace lock allows
concurrent inserts that reference the workspace, including new memberships.

## Delivery

The shared background worker prefers recent history. Each delivery sends at most 20 requests at
least one second apart, newest first within the recent and older groups. Publication, claim and
each request honor live-work priority. Each attempt rechecks the lease, plant scope, purchase key
and held weather before it reserves one call against both the load and UTC-month limit. The reservation
charges the UTC month of final admission under the allowance lock, even if HTTP is delayed.
The last 60 seconds of each UTC month are closed to admission to allow for clock differences.
Failed or interrupted attempts keep their reservations.

Planning, delivery selection and reservation use the same held-version and set-aside rules.
Plants at the same rounded point and access mode share a named run's receipt for its exact
model, kind and first UTC hour. A fixed-lead receipt also belongs to the individual plant.
A complete acquisition immediately satisfies its key. A receipt never adds to the ready count.

A named run may receive one partial recovery per load. The newest stored version is checked
against daylight, excluding the known leading gaps for AIFS and IFS. The scope's planning instant
stays fixed across retries. A recovery reserved by an earlier load also suppresses another recovery
on the same local day. If another worker completes the same point and key first, the held version
avoids another request. The morning worker can use the same complete named runs.

## Failure paths

A strictly decoded empty archive response or an HTTP 400 envelope with boolean `error: true`
and a string reason defers a young named run until expected publication plus 24 hours. At or
after that age, either response schedules that key for recheck 30 days after the observation.
Fixed leads use the 30-day interval immediately. The worker commits each receipt before the next
purchase and can finish a load when all remaining keys are held, deferred or out of scope.
Later purchases require the key to remain covered and eligible. The planner uses the latest
applicable deadline on each key and the earliest of those dates across pending keys.

The twentieth consecutive mature no-data response for a plant's approved history workload
raises an operator alarm. Only a key without an earlier receipt counts: a due recheck that
again yields no data renews its receipt but neither adds to nor resets the count, and it leaves
the trial deadline alone. The reservation records whether the key held a receipt, including the
receipts converted from earlier refusal markers. A matching successor inherits the latest
load's count and hourly trial deadline. Cancellation or a change of revision, rounded point or
access mode starts a fresh count. While the alarm is active, an eligible reservation, recheck
or not, charges one ordinary call and advances the trial deadline by an hour in the same
transaction. A further first-time miss keeps the trial at least an hour from that response. An
interrupted request retains its charge and trial slot. A validated history response that
supplies or confirms stored data clears the count and alarm, also on a recheck. Morning
acquisitions and other plants' responses leave the count alone.

Temporary failures delay the next attempt, and a rate limit can delay all history loads.
Access refusal stops all history until a platform administrator chooses Retry. The monthly cap,
per-load cap and access pause are independent of morning forecasts and market-provider work.

A delivery that stores a series before a transient response resets the failure streak and honors
the provider's cooldown. A database integrity failure stops the load for investigation. Other
unexpected processing failures use the bounded retry schedule and stop after six failures.
Before finishing a slice that skipped requests, the worker rechecks those keys. A skipped key
that is still deliverable uses the same processing-failure schedule on the existing load.
Operations records the exception type and source location. The console shows a processing failure.

## Authorization

The platform administrator can review the quote, preparation status, alarms and limits in the
console. Preparation shows the current load or most recent load other than a finished load with
zero calls. It labels a historical row's calls separately. Readiness and the number awaiting
recheck come from the current plan. Next attempt accounts for the key, trial and ordinary
delivery deadlines. A true stop retains the existing Retry action. Platform Settings starts at 2,500
calls per load and 10,000 per UTC month. The positive
whole-number load limit cannot exceed the month limit, which can be set to at most 1,000,000.
History also leaves at least one fifth of the five-million-call monthly subscription for operations.
Morning forecasts, outage scans and same-day reads use the subscription independently of the history
counter. Exhausting the history budget leaves those operations eligible.
Only platform administrators can change history spending. Support visits have no spending controls in either viewing or editing mode.
Console writes require recent authenticator confirmation. Retry retains committed spend.
Trash fences an open load immediately. Hard purge removes the
plant's load records and keeps shared acquisitions, dated named receipts and monthly usage.

## Data

| Table | Use |
| --- | --- |
| `hosted_weather_weatherhistoryload` | Plant scope, lease, committed calls, fixed-lead receipts, consecutive misses and trial deadline |
| `hosted_weather_weatherhistoryallowance` | Committed reservations for one UTC month |
| `hosted_weather_weatherhistorysettings`, `hosted_weather_weatherhistoryhold` | Limits, access refusal and provider cooldown shared by all loads |
| `hosted_weather_hostedrunrecheck` | Latest mature no-data observation for an exact named key |
| `hosted_weather_hostedrun` | Immutable, versioned weather acquisitions shared across plants |

`hosted_weather_hostedrun` stores 72 hours from a named initialization or 24 hours from a
fixed lead at UTC midnight. Each acquisition has a version starting at one. A row contains five
hourly arrays, grid-cell and elevation provenance, request metadata without credentials, fetch
time and a SHA-256 over the key and weather values. See
[Open-Meteo inputs](../IRRADIANCE.md#open-meteo-inputs) for units and time labels.

## Storage and reuse

- The unique key is point, model, kind, first hour, mode and version. A paid load only uses paid
  rows. A fixed lead has version one.
- "Weather grid cell or height changed" compares stored runs for each active approved plant at its rounded point. For each access mode, model, kind and UTC cycle hour, it compares the latest stored version of a run with the latest stored version of the preceding run as of the check time. Each event stays visible for 14 days from the run's first UTC hour. The row names the model, the UTC run time and whether the grid cell changed or only the height changed. The review reads stored metadata and forecasts continue as before.
- The point is the region location rounded to 0.01 degree. Plants in the same cell share
  history. A move within the cell keeps that history. A move out of it needs a new load.
  The old rows stay.
- For a named run, the loader checks the newest acquisition for missing GHI, DNI, DHI or air
  temperature during daylight over the 72 hours at the rounded point and recorded elevation. It
  ignores the first three stored hours for AIFS and the first hour for IFS. A run is eligible for
  one recovery request per load if the newest version arrived before the load started and less
  than 24 hours after initialization. A successful fetch appends a version even if the values match
  the prior row.
- The morning forecast uses the newest version complete for each forecast day. Its four
  gate runs can be requested or refetched once per check, up to ten checks that day.
  Earlier runs and history come from storage.
- PostgreSQL rejects updates and deletes of stored rows.
- Values the provider did not give are stored as nulls.
- The load continues when the provider returns a finite value outside a field's physical range.

## Tests

- `tests/test_weather_loads.py` covers quotes, publication times, reservation races, lease loss, retry and recovery.
- `tests/test_weather_history_trials.py` covers hourly admission, charge retention, response contention and empty-candidate backoff.
- `tests/test_background_admission.py` covers live priority and sharing the worker with production and past-day jobs.
- `tests/test_hosted_weather_store.py` covers immutable versions, concurrent inserts and stored values.
- `tests/test_admin_plant_console.py`, `tests/test_admin_workspace.py` and `tests/test_platform_workspace_authority.py` cover approval, limits and who may retry.
