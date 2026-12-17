# Background processing

One dispatcher publishes due work to RabbitMQ and workers run it (`src/pyracast/orchestration/`,
`src/pyracast/background/`). Job guarantees: [ARCHITECTURE.md](../ARCHITECTURE.md#background-work); lock
order: [ARCHITECTURE.md](../ARCHITECTURE.md#tenancy-and-authorization).

- Each cycle runs every phase in `src/pyracast/orchestration/dispatcher.py`; a failing phase or item never
  stops the others. A phase stores a failure code, never a message, which could carry provider answers.
- While a database restore's hold stands, no phase runs and only sign-in codes, reset codes and invitations
  asked for since the restore are published ([backups](host-supervision-and-alerting.md#backups)). A hold
  that cannot be read publishes nothing.
- A full queue gets nothing until it drains; the ids wait in the database. The heartbeat renews only after the
  broker answers, so during a broker outage the watchdog restarts the dispatcher.
- On the `method` queue, `collect_morning_weather` precedes private jobs. A private worker can also
  claim a due opportunity before claiming its job. Busy workers yield without spending private attempts.
  `morning_opportunity_open` protects live work even without plants. Background selection and market
  reservations and claims check it. Outside live priority, reconciliation prunes old sealed or superseded
  checks in batches.
- Dispatch publishes pending weather first, then expires bounded batches of claims even without
  plants. Unarmed calls refund the original month. Armed calls retain the charge. The point feed
  consumes each outcome once. Quiet passes open qualifying feeds and close fulfilled entry work
  even behind a hold or limit.
- Weather candidates skip locked points. Account admission runs before dispatch and again under
  lock before purchase. Expiry and publication still run during account holds.
- Background loads (production file imports, weather history, initial production, past days) run one at a time and wait around the
  morning update and while live work is open (`src/pyracast/method_forecasts/background_admission.py`).
- Earlier weather runs at tier 3 after ordinary background work and before internal tasks. The dispatcher rotates points by
  their last earlier-history turn. A worker checks live demand and ordinary weather again at
  claim, reservation and send. A new priority can cancel an unsent call and refund both debits.
  See [earlier weather](weather-extensions.md) for spending and recovery.
- `PRODUCTION_IMPORT` runs on the retrospective queue. The dispatcher ranks ordinary imports first at tier −1,
  reserves a single unit and counts its live lease or dispatch against the same background limit.
  Reading and writing use separate claims. Review holds no worker. Imports never direct weather purchases.
  Preparation is requested once on completion or
  interruption after saving values.
- Cancelling an active claim fences its worker until the lease ends. Retention expires uploads
  after 24 hours independently of background admission, including jobs waiting for review or a
  write and jobs whose leases have lapsed. Terminal jobs clear the upload and keep the refused
  rows separately for download.
- A new job kind needs its actor in `src/pyracast/orchestration/kinds.py` and its bound in
  `pyracast.background.deadlines.ACTORS`. Dramatiq never retries: a claim that loses a lock ends quietly, any
  other escaped exception dead-letters the message, and the dispatcher sends the row again while it is due.
- Dramatiq's time limit works only after `process_boot`, which the `worker` command emits itself. Outside
  development a missing broker URL is an error.
- Equal morning deadlines rotate by workspace, then plant. Only a committed claim moves the turn.
  Window checks precede catch-up work. Internal work waits for ordinary work in its lane.
  The worker gives morning and market actors equal priority among prefetched messages.
  The market permit protects deadlines within 30 minutes, then rotates peers in the same tier.
  The dispatcher rechecks priority at claim. A reservation or duplicate message earns no turn.
- Background admission probes up to five candidates per group and skips locked rows.
  Shared weather uses point service time independent of subscriber count. Ordinary imports,
  preparation and past estimates precede internal tasks. Reading and writing an import each
  count when the worker acquires the lease.
- `uv run --locked python scripts/measure_capacity.py --profile all --json` measures selection,
  PostgreSQL leases and completion with synthetic work and simulated transport delays.
  Compare service and mail separately. Temporary tables keep live turns and jobs untouched.

## Clock ladder

- Actor time limit < job lease < worker drain < Compose stop grace < systemd stop timeout, so an interrupted
  actor stops before its lease can be claimed again and a service drains before it is killed. Derive bounds in
  `src/pyracast/background/deadlines.py`; tests check the order.
- The health lag must exceed one dispatcher cycle plus the poll interval, or every phase reads as stale.
- Every job actor starts and ends with fresh database connections. Client keepalives and `tcp_user_timeout`
  end a call to a database peer that is gone after about `DATABASE_DEAD_PEER_SECONDS`; the pin allows one more
  probe interval, a connect and 10 s, inside the statement bound. A statement the server has received is
  bounded by `statement_timeout`; a live server that accepts no sent data for `tcp_user_timeout` is dropped
  as gone.
- A worker thread busy past its actor's `longest_run` plus `WORKER_LIVENESS_SLACK` fails the `worker` and
  `notifications` container check (`src/pyracast/background/liveness.py`).
