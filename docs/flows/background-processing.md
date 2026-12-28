# Background processing

One dispatcher publishes due work to RabbitMQ and workers run it (`src/pyracast/orchestration/`,
`src/pyracast/background/`). Job guarantees: [ARCHITECTURE.md](../ARCHITECTURE.md#background-work);
lock order: [ARCHITECTURE.md](../ARCHITECTURE.md#tenancy-and-authorization).

- Each cycle runs every phase in `src/pyracast/orchestration/dispatcher.py`; one failure never stops
  others. Phases record failure codes, never provider messages.
- During a restore hold, no phase runs; only sign-in/reset codes and invitations requested since
  the restore publish ([backups](host-supervision-and-alerting.md#backups)). Unreadable holds
  publish nothing.
- Work for full queues waits in PostgreSQL. Heartbeats renew after broker answers, so
  the watchdog restarts the dispatcher during outages.
- `morning_opportunity_open` protects live work across background selection, market reservations and
  claims. Outside live priority, reconciliation prunes old sealed or superseded checks.
- Market dispatch runs live work (plans, yesterday, then newest nightly checks by customer rank),
  then outside mornings directory updates, past plans and past readings through the same market
  road (`reserve`, `deliver_meter_period`); real-time days that every plant on the feed holds in a
  complete settled month come last, and a past plan waits only for the other readings of its
  customer rank or better. Local checks continue during cooldowns and full queues.
  `refresh_market_directory` fetches one list per source, keeping its lease if requesters leave.
- Dispatch publishes pending weather first, then expires claim batches. Unarmed calls refund the
  original month; armed calls keep charges. Point feeds consume each outcome once; quiet passes open
  qualifying feeds and close fulfilled entry work despite holds or limits.
- Plants whose mail reaches somebody go first, then plants a customer can open, then the rest
  (`src/pyracast/regions/customer_order.py`), in the morning, the night's market reads and the
  background; rotation stays inside a rank. Weather histories do not rotate: a finished point's new
  runs come first, then the point that lacks least, as no plant gets a forecast before its whole
  history is in. Morning weather checks, forecasts and forward updates share one order, in that sequence
  within a rank: a message runs the first that can run, and is not sent again while queued
  (`morning_turns.py`). No update or file waits for due work of plants after it.
- Background loads yield to mornings and live forecasts/weather looks and run side by side on two
  resources (`src/pyracast/method_forecasts/background_admission.py`): weather points up to
  `WEATHER_POINTS` and the account's processing slots, and one computation (imports, past-day
  updates, [kept pasts](kept-past.md), past estimates). Neither waits for market reads or meter
  projections. Freed places and market turns refill every two seconds between cycles.
- Forecast updates use three bands (`src/pyracast/accounts/fairness.py`):
  `update_forecast_forward` (singly via `FORWARD_UPDATE_LOCK`, behind `customer_work_held`,
  ordered by customer rank then band; internal workspaces yield to customer refreshes) publishes
  on commit, finish/supersede and between cycles — clearing its reservation on send failure or
  morning hold — running band 0 (newest today/tomorrow, tomorrow first) then band 1 while holding
  background computations; `update_forecast_background` runs band 2 (past days and superseded
  issues, direct first, newest first). Replays commit under `lock_plant_for_forecast`, dropping
  stale work without spending attempts.
- [Earlier weather](weather-extensions.md) follows ordinary weather. Workers recheck priority before
  claim, reservation and send locks, keeping "no" for five seconds from the question and one from its
  answer; new priority cancels unsent calls.
- `PRODUCTION_IMPORT` leads computations, following them up to an hour for unapproved plants; an
  internal workspace's waits for all ordinary work.
- Cancelling a claim fences its worker until lease end. Uploads expire 24 hours after arrival or
  confirmation (30 days while awaiting plant approval, until which no worker claims them); terminal
  jobs clear uploads and keep refused rows.
- Job kinds need actors in `src/pyracast/orchestration/kinds.py` and bounds in
  `pyracast.background.deadlines.ACTORS`. Lock loss ends quietly and escaped
  exceptions dead-letter. Time limits activate after `process_boot` (`worker`).
- Within a rank, window checks precede catch-up and equal morning deadlines rotate by workspace then
  plant on committed claims. The market permit protects deadlines within 30 minutes before rotating.
- Background admission skips locked rows; the weather account is asked before dispatch and under lock
  before purchase.

## Shared meter work
- The market account admits one public period at a time, even without a current plant. Each claim owns
  a new generation; sign-in and each page arm before send, and retained receipts finish interrupted
  claims without repurchasing.
- Projections recheck plant, configuration, connection revision and active
  subscription without a market permit. Yesterday and actionable
  corrections inside the forecast window run foreground; other held days run as guarded background
  work, marked per send and cleared on send failure, missed claim, supersede or expiry.
  Workers check live work before locking the region and recheck morning protection at claim time.
  Receipts and new nightly checks project at once. Dispatch sweeps a feed for missed deliveries
  for five minutes after an answer and every tenth cycle.

## Clock ladder

- Each bound stays shorter than the next — actor time limit, job lease, worker drain, Compose stop
  grace and systemd stop timeout.
- Health lag must exceed one dispatcher cycle plus poll interval, or phases read stale.
- Every actor starts and ends with fresh connections. Client keepalives and `tcp_user_timeout` end
  dead-peer calls after about `DATABASE_DEAD_PEER_SECONDS`.
- Worker threads busy past `longest_run` plus `WORKER_LIVENESS_SLACK` fail their service's
  liveness (`src/pyracast/background/liveness.py`).
