# Issue forecasts at plant update times

Enrolled plants in Europe/Istanbul have one job per morning for today, tomorrow and the day
after. Its reference is 05:40 UTC (08:40 local). Each day issues when its weather is settled,
or uses the available fallbacks at the 05:55 check. A later check can recover missing weather through
08:55 UTC (11:55 local). A morning missed in downtime runs its final check once, late, until the
reference's local midnight. Forecast emails use the newest eligible live issue for each day.

## Entry points

- The dispatcher runs `method` first, before notifications and provider collection. The shared worker consumes
  `issue_method_forecast` messages from the `method` queue.
- The plant review page offers **Edit forecast details** for an approved single-axis plant
  with an existing facts revision. A platform administrator saves the altitude, history start
  and reason. The save locks and checks the administrator before locking the workspace, then
  checks the shown facts and location revisions, requires a qualified zone, and stores the
  current coordinates with the new revision. If the plant changes or becomes ineligible, the
  console offers **Reload plant**. The history date input accepts production start through
  plant-local today, inclusive. The summary and the editor use the same plain decimal altitude.
- The declaration migration stamps each existing facts revision with the plant's only point.
  Before changing the schema it refuses a revision recorded before the plant's first approved
  configuration, and every plant with facts that has been at more than one point: its
  configurations differ from its region's point, or an approved location request of its region
  targets another point or has no configuration at or before its base revision to show where
  it started. A request that only corrected the time zone at a configured point does not count.
- The form proposes the existing altitude within the same 0.01-degree cell. For a different
  cell it proposes the earliest stored elevation at that point when available. The proposal
  keeps an existing history start. An initial proposal uses the later of the production start
  and plant-local today minus 365 days.
- Every slot pins the [capacity list](plant-capacity.md) recorded by the slot time and reads the
  row in force for each target day. Input history starts at the later of the facts history date
  and the first capacity day.
- `pyracast forecast_method_status --username USER --plant-id ID [--slots N]` prints the latest
  facts and capacity revisions, recent jobs, their phases and completed checks. It groups issues by morning
  reference and lists their labels, origin, status, runs, energy and compute time.
  `--export-inputs SLOT_ISO` exports one entry per recorded computation call, ordered by the
  first target day. Each entry contains the target days, canonical input JSON and whether its
  digests match the recorded issues. The export also reports whether every call matches.
  Write these exports to the private analysis directory.
- `forecast_method_status --username USER --plant-id ID --arrivals [--days N]` summarizes
  completed mornings, run requests and outcomes, forecast fallback choices, and sent emails
  from stored records. The default is 30 days, with a limit of 1 to 92; it makes no weather requests.
  Request counts are those recorded by completed checks; a late final check counts under 08:55.
- See [Past-day forecast calculations](retrospective-values.md) for the console and command.

## Sequence

1. The dispatcher opens one row per plant and morning. Before taking a lease for a due check,
   the worker selects the configuration and facts at the reference. A configuration from another
   region revision ends the job before a weather request. A missing configuration records
   `no_configuration`.
2. The worker requests needed morning runs at most once each. It prepares ready days using
   stored weather and meter evidence at the reference.
3. After taking the commit locks, the worker checks lease ownership and location. It commits
   ready future days with the check's observations, then today and the check record. It finishes
   the job or sets the next check time.

Window checks are scheduled at 05:40, 05:45, 05:50 and 05:55 UTC. Catch-up checks run every
30 minutes from 06:25 through 08:55 UTC. The dispatcher opens the day's job until the
reference's local midnight for plants that lack it. A check can request weather only if a fresh
claim starts it before the next point on the morning grid; the final check, 08:55, can be paid
until local midnight. The claim records the started check before any request, and each check is
paid at most once. A window job whose window checks have passed ends its window at the due
check: the latest catch-up check, or the final check once the grid has passed. Missed checks
collapse into that one paid check, and the final check is never skipped. A reclaim of an
interrupted check stays unpaid; after its check's label deadline it computes nothing and hands
the next unstarted check, at the latest the final check, to a fresh claim. The record keeps
the scheduled and actual start times. Window issues display 08:40.
Catch-up checks can issue an unpublished day or recover the morning run of an older or dropped
member. A check read before its label deadline (06:25 for a window check, the next grid point
otherwise, 09:25 for the final check) displays the window reference or its check time; a late
check displays the time its weather was in hand. A retry reuses its first attempt's weather
snapshot and label. No claim from 09:25 on writes today; today keeps the newest issue it
already has, yesterday's day-ahead issue when the whole morning was missed. The worker uses
the morning's committed issues to find missing runs after a restart. A known permanent gap for that day needs no further check. A catch-up keeps the morning
reference for gate, history, meter, facts and configuration.

## Data

| Table | Use |
| --- | --- |
| `plants_plantmethodfacts` | Immutable altitude, coordinates and history start, with operator and reason |
| `plants_plantcapacity`, `plants_plantcapacityrow` | Immutable dated panel capacities and export limits, selected at the live slot or pinned by the retrospective request |
| `method_forecasts_methodslotjob` | Unique plant and morning reference, phase, lease, attempts, next check, latest started check, request cooldown, refused-key flag and observations awaiting check completion, with their weather snapshot |
| `method_forecasts_methodcheck` | One immutable record per completed check with queue timing, per-day run outcomes, commits and fallbacks, late-arrival days and yesterday's meter coverage |
| `hosted_weather_hostedrun` | Immutable, credential-free weather acquisitions keyed by point, model, kind, first hour, mode and version |
| `plants_methodissue` | Unique plant, version, slot and target day. Stores the morning reference, pinned facts and capacity revisions, status, input digests, target run ids and SHA-256 digests, and issued figures with frozen outage scenarios. The immutable `stages` object stores hourly calculation checkpoints for issued days and is NULL when unrecorded. Origin is `live` or `retrospective`. A retrospective row requires `issued` status and a calculation time at or after its day's cutoff. |

## Authorization

An active platform administrator is required to inspect method status or save forecast details. Dispatch and delivery use the
application database role. Scheduling requires current location approval, enrollment and the
Europe/Istanbul timezone. The worker locks the tenant, region, plant and job before claiming
or writing an issue.

## Customer reads

- `plants.issue_choice.chosen_days` reads paid live options for every requested day through
  `issue_options` in one statement. Issues must be known at read time and, for a past day,
  issued strictly before its stored cutoff. Today and later days require the issue's saved
  configuration location to match the plant's current location. Options are ordered by newest label first, so an
  eligible catch-up replaces the morning row and displays its own update time. The chosen
  issues are loaded together after selection. A day with no eligible method issue carries an
  empty result. The forecast for today and later days is stale when more than one day and
  fifteen minutes have elapsed since issuance.
- `retrospective_days` returns the paid retrospective issue with the latest update time for each
  past local day in the requested range. It has no caller yet.
- Generation, the days response and Comparison use the shared selector. The days response
  supplies the saved offline figures. Generation, its CSV filename and the saved page use
  the issue's update time. Stored `ForecastIssuance` rows have no customer forecast reader.
- The forecast email uses `issued_days` to select issues for both days at the current location.
  It bounds the update by the send slot and the issue time by the preparation deadline and
  uses the issue's saved 60-minute figures. A late issue's label is the time its check's
  weather was in hand, so a reminder whose send slot is earlier never selects it. The email
  waits for a morning job in its window and, from 09:25, for the morning's final check still in
  flight, and judges freshness by the morning reference. If today's update fails, the email uses the
  newest earlier eligible issue for today. The delivery stores tomorrow's selected issue.
  See [reminder delivery](reminder-delivery.md).

## Failure paths

| Condition | Result |
| --- | --- |
| A waiting job has a slot from the old clock | The worker marks the job `stale` with `schedule_changed` before taking an attempt. |
| Configuration at the slot belongs to an earlier region revision, or an active plant has moved to an unqualified zone | The worker marks the waiting job `stale` with `region_changed` before fetching weather. A suspended plant keeps its waiting job. |
| No configuration at the slot, unsupported mounting, incomplete facts, or facts recorded for another 0.01-degree cell than the plant's current location | All three days record `no_configuration`, `unsupported_mounting` or `facts_incomplete`. A retrospective unit records the same reason, and the console offers no retrospective period until facts are saved for the current cell. |
| Weather data key refused (401 or 403) | Record the refusal and compute from held weather in the same delivery. The job makes no further requests or catch-ups that morning. |
| Run refused (400), empty, incomplete, invalid or temporarily unavailable | Record the miss and continue checking until the window closes. Use the newest complete held fallback at 05:55. Empty runs count as late, invalid responses are recorded separately, and a permanent gap settles the member immediately. |
| Provider sends Retry-After | Stop requests in the current check and skip requests in later checks before the cooldown expires. Keep the later of the stored and new deadlines. The window deadline still applies. |
| Insufficient inputs | Reconsider the day at the next window check. Record the failure at the final window check or when a refused key closes the window. An unsuccessful or unchanged catch-up computation writes no issue. |
| 40 s request start cutoff reached | Record each needed run skipped for time as a `transient` miss with `requested` false and compute ready days from held runs. |
| Compute budget or calculation failure | Retry with held weather and the first attempt's weather snapshot. The check record retains the first attempt's start, observations and committed days. A retry is paid only for a check later than the started check. When the window's attempts run out, record exhaustion for the days without a row and hand over to catch-up. |
| Lost lease | Keep the spent attempt. Resume a check with saved observations and include its earlier commits in the record. Otherwise the unpaid reclaim skips to the next grid check, recomputes the window end at 05:55 before 06:25, or, after its check's label deadline, computes nothing and hands the next unstarted check to a fresh claim; an interrupted final check is recomputed unpaid from held weather. An earlier interruption or failure never consumes the final check. A later morning supersedes yesterday's job. |
| Location revision or approval changed before commit | End the job as stale and keep committed issues with their recorded provenance. |

## Rules and invariants

- A morning starts on or after the first facts revision and the current region revision's approval time.
  This applies to plants approved without a provider site. Method jobs from
  former update times become stale without requesting weather. Provider forecasts and paired
  actuals due at 05:40 UTC wait while the morning job is active in its window, up to the first
  catch-up check at 06:25 UTC. Provider account state and quota affect only provider collection.
- The newest cycle whose inferred publication time is at or before the slot is tried first.
  This gate run is tried even if it predates 00:00 UTC two days before the target. The provider's
  response determines whether the run is usable. Fallbacks go from newest to oldest and stop at
  that 00:00 UTC floor. For the day after tomorrow, ICON can also use its previous evening's
  18:00 UTC run when its morning gate run is incomplete.

  | Member | UTC cycles | Publication lag |
  | --- | --- | --- |
  | ICON Global | 00:00 | 5 h |
  | GFS | 00:00 | 5 h 30 min |
  | AIFS 0.25° | 00:00, 18:00 | 6 h 30 min |
  | IFS 0.25° | 18:00 | 8 h |

- A named run needs GHI, DNI, DHI and air temperature for every daylight hour. Night gaps
  can remain missing. The permanent leading radiation gaps are three stored hours for AIFS,
  one for IFS and zero for ICON and GFS. A missing daylight hour can be recovered inside the
  run's 72-hour span when the latest version arrived less than 24 hours after initialization.
  Each day reads the newest version that covers its daylight.
- A complete morning requests four runs. Each can be requested or refetched once per check,
  up to 17 window requests and 24 catch-up requests per job. Each logical check is paid at most
  once, by the fresh claim that starts it; a window end run at a catch-up time counts as that
  check. At the final paid window check,
  the worker can request the optional ICON run once after checking all gate runs. It reuses
  a complete held version and observes the same cooldown, key and time limits as the gate
  requests. Fallback reasons, late days and catch-up decisions follow the gate outcomes.
  Plants at the same point and mode
  share held complete runs and partial versions fetched at or after the scheduled check.
  History uses held rows and follows the D+1 gate relation, the 00:00 UTC D-2 fallback and
  the fixed 24-hour archive. Disabling `REQUEST_PREVIOUS` stops the optional request while
  preserving selection from held weather for replay.
- The method accepts valid whole UTC meter hours and pairs of valid native half-hours from one
  configuration that exactly fill a UTC hour. It sums the two interval energies in MWh, including
  zero, and records the later observation time. Either missing or invalid half withholds the
  hour. Overlapping newer configuration evidence takes precedence. Training excludes affected
  hours when a recorded outage applies a known operating limit.
- The morning readiness check uses yesterday in the timezone of the latest configuration visible
  at the reference. Yesterday before that configuration's production start is ineligible.
  Training begins on or after the first dated capacity row. Replay uses the saved reference,
  cutoffs, capacity, meter selection policy and source evidence. Issues recorded before the
  pair policy used valid whole hours.
- The actor limit is 210 s and the lease is 300 s. Completed checks return their attempt.
  Crashes and compute failures spend attempts within a budget of five unsuccessful attempts per
  phase. A spent window hands over to catch-up in the claim, without a lease or an attempt; a
  refused key, a spent catch-up or a window that started the final check ends the job.
- Keep `empty` and `invalid` outcomes readable in stored checks when rolling back the response
  classifier, so a worker can resume an in-flight morning.
- Issued figures are stored at 30 and 60 minutes with the export limit in effect on the target
  date. The figures and frozen outage scenarios span the whole local day, including 23- and
  25-hour days, using daylight at the plant's region point. The scenario uses the median steps
  already capped at the export limit.
  A DC derating scales the capped power and can give a slightly low result near the export limit.
- The issue insert also stores the hourly stage values from the issuing calculation. If collection
  of the stage values fails, the worker logs `method_stages_unrecorded` and issues the figures with
  `stages` NULL.

## Paired outage shadow evaluation

An active platform administrator can run `pyracast evaluate_outage_shadow
--username ADMIN --plant-id ID --from YYYY-MM-DD [--to YYYY-MM-DD]`. The operator entry reads one plant and up to seven consecutive completed
local dates in one read-only snapshot and emits JSON. For each date it uses the latest paid
live issue referenced on the preceding local date and published before the forecast cutoff.

The original path replays the issue's inputs and checks the archived digests and hourly forecast.
The shadow path keeps the same inputs and method version and withholds only whole training hours
that overlap exact support of pending candidates known strictly before the original reference.
Candidate evidence and actual readings must match the issue's historical configuration, including
its location and meter basis.

Both errors use the same valid observed daylight hours. The report counts missing pairs,
provisional paired readings and excluded training hours per issue. The aggregate gives the
hour-weighted baseline and shadow MAE in MWh and the shadow minus baseline difference. A
date with no candidate, compatible input or valid observed hour reports its status without
an error value. The trial makes no forecast, incident or calibration writes.

## Tests

The `tests/test_method_*.py` files pin the gate, history and meter vintage, payloads, retries,
leases, commands and customer read isolation. `tests/test_published_series.py` covers registered
series names, immutability, the known-series constraint and the absence of application writers.
`tests/test_method_reads_unchanged.py` checks that application code has no readers for the rows.
`tests/test_issued_forecasts.py` covers issue eligibility and the cutoff rules for customer reads
and email. The PostgreSQL schema and purge tests cover immutability, same-plant references and
deletion order.
`tests/test_retrospective_issues.py` covers origin constraints, issue selection, operator status
and unchanged customer reads.
`tests/test_method_same_day.py`, `tests/test_method_email_same_day.py` and
`tests/test_same_day_reads.py` cover isolated commits, fallback and the latest eligible issue
in forecast emails and customer reads.

`tests/test_outage_shadow.py` checks the read-only operator boundary, exact historical masking and paired scoring.
