# Background processing

One dispatcher publishes due work to RabbitMQ and workers run it (`src/pyracast/orchestration/`,
`src/pyracast/background/`). Job guarantees: [ARCHITECTURE.md](../ARCHITECTURE.md#background-work);
lock order: [ARCHITECTURE.md](../ARCHITECTURE.md#tenancy-and-authorization).

- Each cycle runs every phase in `src/pyracast/orchestration/dispatcher.py`; a failing phase or item
  never stops others. Phases store failure codes, never messages that could carry provider answers.
  Shared admission and withdrawal answers are evaluated lazily once per cycle after live-work
  scheduling writes, invalidated if reconciliation writes facts, recovers meter jobs or raises
  during those steps, and rechecked fresh before background slot reservation and locked planning
  writes.
- During a database restore hold, no phase runs and only sign-in codes, reset codes and invitations
  requested since the restore publish ([backups](host-supervision-and-alerting.md#backups)). An
  unreadable hold publishes nothing.
- Full queues receive nothing until drained; their work waits in PostgreSQL. Heartbeats renew only
  after broker answers, so the watchdog restarts the dispatcher during broker outages.
- On the `method` queue, `collect_morning_weather` precedes private jobs; private workers may claim a
  due opportunity first. Busy workers yield without spending private attempts.
  `morning_opportunity_open` protects live work even without plants, checked by background
  selection, market reservations and claims. Outside live priority, reconciliation prunes old sealed
  or superseded checks in batches.
- Market dispatch schedules live work before applying directory evidence in bounded batches across
  workspaces. Local checks continue during cooldowns and queue saturation.
  `refresh_market_directory` downloads one complete list per source behind live work; its lease
  survives requester departure.
- Dispatch publishes pending weather first, then expires bounded claim batches even without plants.
  Unarmed calls refund the original month; armed calls keep charges. Point feeds consume each
  outcome once. Quiet passes open qualifying feeds and close fulfilled entry work despite holds or
  limits.
- Weather candidates skip locked points. Account admission runs before dispatch and under lock
  before purchase. Expiry and publication still run during account holds.
- Background loads (production imports, weather history, initial production, past days) run one at a
  time, waiting around morning updates and open live work
  (`src/pyracast/method_forecasts/background_admission.py`).
- Earlier weather runs at tier 3 after ordinary background work and before internal tasks, rotating
  points by last turn. Workers recheck live demand and ordinary weather at claim, reservation and
  send; new priority cancels unsent calls and refunds both debits
  ([earlier weather](weather-extensions.md)).
- `PRODUCTION_IMPORT` runs on `retrospective`; ordinary imports rank first at tier −1, reserving one
  background slot. Reading and writing claim separately; review holds no worker; imports never
  trigger weather purchases. Completion or post-write interruption requests preparation once.
- Cancelling an active claim fences its worker until lease end. Retention expires uploads after 24
  hours regardless of admission, including review, write-waiting and lapsed-lease jobs. Terminal
  jobs clear uploads and keep refused rows for download.
- New job kinds need actors in `src/pyracast/orchestration/kinds.py` and bounds in
  `pyracast.background.deadlines.ACTORS`. Dramatiq never retries: lock loss ends quietly, escaped
  exceptions dead-letter, and dispatch republishes due work. Time limits activate after
  `process_boot` (emitted by `worker`); outside development, missing broker URLs error.
- Equal morning deadlines rotate by workspace, then plant; only committed claims advance turns.
  Window checks precede catch-up; internal work waits for ordinary work in its lane. Morning and
  market actors share top prefetch priority. The market permit protects deadlines within 30 minutes
  before rotating same-tier peers; claims recheck priority, and reservations or duplicates earn no
  turn.
- Background admission probes up to five candidates per group and skips locked rows. Shared weather
  uses point service time independent of subscriber count. Ordinary imports, preparation and past
  estimates precede internal tasks. Import read and write each count at lease claim.
- `uv run --locked python scripts/measure_capacity.py --profile all --json` benchmarks selection,
  leases and completion on temporary tables without touching live turns or jobs.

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
