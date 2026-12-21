# Background processing

One dispatcher publishes due work to RabbitMQ and workers run it (`src/pyracast/orchestration/`,
`src/pyracast/background/`). Job guarantees: [ARCHITECTURE.md](../ARCHITECTURE.md#background-work);
lock order: [ARCHITECTURE.md](../ARCHITECTURE.md#tenancy-and-authorization).

- Each cycle runs every phase in `src/pyracast/orchestration/dispatcher.py`; a failing phase or item
  never stops others. Phases record failure codes only, never provider messages. Shared admission and
  withdrawal answers evaluate lazily once per cycle after live-work scheduling, invalidate if
  reconciliation writes facts, recovers meter jobs or fails, and recheck before background reservation
  and locked planning writes.
- During a restore hold, no phase runs; only sign-in codes, reset codes and invitations requested since
  the restore publish ([backups](host-supervision-and-alerting.md#backups)). An unreadable hold
  publishes nothing.
- Full queues pause until drained; work waits in PostgreSQL. Heartbeats renew after broker answers, so the
  watchdog restarts the dispatcher during outages.
- On `method`, `collect_morning_weather` precedes morning jobs; private workers may claim a due
  opportunity first, yielding without spending attempts. `morning_opportunity_open` protects live work
  across background selection, market reservations and claims. Outside live priority, reconciliation
  prunes old sealed or superseded checks. Subordinate `shadow` jobs dispatch at most one per cycle on
  the same actor (ordinary before internal), yielding to morning windows, `live_work_open` and running
  shadow leases, and expire at local midnight.
- Market dispatch schedules live work before directory updates in bounded workspace batches. Local
  checks continue during cooldowns and queue saturation. `refresh_market_directory` fetches one list
  per source behind live work; its lease survives requester departure.
- Dispatch publishes pending weather first, then expires claim batches. Unarmed calls refund the
  original month; armed calls keep charges. Point feeds consume each outcome once; quiet passes open
  qualifying feeds and close fulfilled entry work despite holds or limits.
- Weather candidates skip locked points; account admission runs before dispatch and under lock before
  purchase. Expiry and publication continue during account holds.
- Background loads (imports, weather history, initial production, past-day updates, past estimates) run
  singly behind mornings and live work (`src/pyracast/method_forecasts/background_admission.py`).
  Forecast updates use three bands and fair rotation (`src/pyracast/accounts/fairness.py`):
  `update_forecast_forward` (singly via `FORWARD_UPDATE_LOCK`, behind quiet and `live_work_open`) runs
  band 0 (newest today/tomorrow, tomorrow first) then band 1 (other forward days); superseded
  post-cutoff issues skip updates. `update_forecast_background` runs band 2 (past days and superseded
  day-ahead issues, direct before training-only, newest first). The 31-day training tail admits whole
  calls, so the last call can also update day 32. Replays commit under `lock_plant_for_forecast`,
  discarding stale work without spending attempts.
- Earlier weather runs at tier 3 after ordinary work and before internal tasks, rotating by last turn. Workers
  recheck priority at claim, reservation and send; new priority cancels unsent calls and refunds debits
  ([earlier weather](weather-extensions.md)).
- `PRODUCTION_IMPORT` runs on `retrospective` at tier −1; reading and writing claim separately without buying
  weather, and completion requests preparation once.
- Cancelling a claim fences its worker until lease end. Retention expires unfinished uploads after 24 hours;
  terminal jobs clear uploads and keep refused rows.
- New job kinds need actors in `src/pyracast/orchestration/kinds.py` and bounds in
  `pyracast.background.deadlines.ACTORS`. Dramatiq never retries: lock loss ends quietly, escaped exceptions
  dead-letter, and dispatch republishes due work. Time limits activate after `process_boot` (`worker`);
  missing broker URLs error outside development.
- Equal morning deadlines rotate by workspace then plant on committed claims; window checks precede catch-up,
  and internal work waits for ordinary work. Morning and market actors share top prefetch priority. The market
  permit protects deadlines within 30 minutes before rotating; claims recheck priority, and reservations or
  duplicates earn no turn.
- Background admission probes up to five candidates per group, skips locked rows, uses point service time for
  shared weather, and ranks ordinary work before internal tasks; import read and write each count at claim.
- `uv run --locked python scripts/measure_capacity.py --profile all --json` benchmarks selection, leases and
  completion on temporary tables.

## Shared meter work
- The market account admits one public period at a time, even with no current plant. Each claim owns
  a new generation; sign-in and each data page arm before send. Retries restart at page one.
  Retained receipts finish interrupted claims without repurchasing.
- Public completion commits before private delivery. Projections recheck plant, configuration,
  connection revision and active subscription without using a market permit. Priority follows the
  day's present obligation: yesterday and actionable corrections inside the forecast input window
  run foreground with the present deadline; every other held day runs as guarded background work,
  marked per sent message and cleared on send failure, unsuccessful claim, supersede or expiry.
  Dispatch reconciles missed deliveries from held answers.

## Clock ladder

- Each bound stays shorter than the next — actor time limit, job lease, worker drain, Compose stop
  grace and systemd stop timeout — so interrupted actors stop before lease re-claim and services
  drain before kill. Derive bounds in `src/pyracast/background/deadlines.py`; tests check ordering.
- Health lag must exceed one dispatcher cycle plus poll interval, or phases read stale.
- Every actor starts and ends with fresh connections. Client keepalives and `tcp_user_timeout` end
  dead-peer calls after about `DATABASE_DEAD_PEER_SECONDS`. Statements obey `statement_timeout`;
  unacknowledged live servers drop after `tcp_user_timeout`.
- Worker threads busy past `longest_run` plus `WORKER_LIVENESS_SLACK` fail `worker` and
  `notifications` liveness (`src/pyracast/background/liveness.py`).
