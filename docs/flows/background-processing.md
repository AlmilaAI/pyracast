# Background processing

How the single dispatcher schedules durable work onto RabbitMQ and workers claim, fence and
execute jobs. Shared job guarantees live in
[ARCHITECTURE.md](../ARCHITECTURE.md#background-work) and lock order in
[ARCHITECTURE.md](../ARCHITECTURE.md#tenancy-and-authorization).

## Where

- `src/pyracast/orchestration/dispatcher.py`, `kinds.py`, `background.py` — dispatch phases,
  job kinds and background orchestration.
- `src/pyracast/background/claims.py` (`claim_unless_contended`, `is_lock_contention`),
  `retry_policy.py`, `deadlines.py` (`ACTORS`), `liveness.py` — lock-contention helpers,
  retries, timeouts and worker liveness.
- `src/pyracast/regions/customer_order.py`, `src/pyracast/accounts/fairness.py` — customer
  ranking and 3-band forecast-update fairness.
- `src/pyracast/method_forecasts/background_admission.py`, `morning_turns.py` — concurrency
  lanes and morning turn ordering.

## How it works

1. Each cycle runs every phase in `dispatcher.py`, and every part of `background`, independently
   (recording failure codes, never provider messages). Full-queue work waits in PostgreSQL; heartbeats renew only after broker
   acknowledgement so the watchdog restarts a wedged dispatcher.
2. **Priority (`customer_order.py`):** mailed plants rank first, then customer-visible plants,
   then internal/rest; rotation stays within a rank. `morning_opportunity_open` shields live
   work across background selection, market reservations and claims; morning weather checks,
   forecasts and forward updates share one turn queue (`morning_turns.py`).
3. **Background lanes (`background_admission.py`):** background work yields to mornings and
   runs concurrently on two lanes — weather points (up to `WEATHER_POINTS` and account slots,
   newest/nearest-complete first, [earlier weather](weather-extensions.md) after ordinary) and
   one computation (`PRODUCTION_IMPORT` first, then past updates, [kept pasts](kept-past.md),
   past estimates, [many days to a job](past-days-pass.md)). Neither waits on market reads
   or meter projections. A weather turn that brought weather publishes the next one itself
   (`publish_next_weather`); one whose worker is told to stop (`DRAINING`) ends after what is
   under way, and its point goes on at once.
4. **Forecast updates (`fairness.py`):** `update_forecast_forward` (serialized via
   `FORWARD_UPDATE_LOCK`) runs bands 0–1 (today/tomorrow, holding background computations);
   `update_forecast_background` runs band 2 (past/superseded).
5. **Shared meter work:** market account admits one public period at a time with per-claim
   generations and pre-send arming; projections recheck plant/config/connection without a
   market permit, prioritizing yesterday and actionable forecast-window corrections.

## Must hold

- **Restore hold:** during a restore hold, no phase runs — only post-restore sign-up,
  verification, sign-in/reset codes and invitations publish
  ([backups](host-supervision-and-alerting.md#backups)); unreadable holds publish nothing.
- **Contended locks (`background/claims.py`):** `claim_unless_contended` rolls back claim-stage
  lock timeouts/deadlocks (`is_lock_contention`) and leaves the job unclaimed without spending
  an attempt. Post-claim finish-commit contention behaves per runtime
  (`method_forecasts/runtime.py`, `retrospective_runtime.py`, `production_import_runtime.py`,
  `metering/jobs.py`): it may re-raise, refund an attempt conditionally, or wait for lease
  expiry.
- **Market hand-over:** a job that cannot be queued gives the market account back at once
  (`withdraw_reservation`); expiry is for crashes. A failed turn is retried once, then by the next
  cycle (`MarketTurns`). A duplicate message never repeats a successful read; crash recovery may
  (`tests/test_market_hand_over.py`).
- **Fencing and registration:** cancelling a claim fences its worker until lease expiry. Every
  job kind needs an actor in `kinds.py` and bounds in `pyracast.background.deadlines.ACTORS`.
  Lock loss exits quietly; escaped exceptions dead-letter.

## Clock ladder

- Each timeout stays strictly shorter than the next: actor time limit < job lease < worker
  drain < Compose stop grace < systemd stop timeout.
- Health lag must exceed one dispatcher cycle plus poll interval, or phases read stale.
- Actors start and end with fresh DB connections; client keepalives and `tcp_user_timeout`
  abort dead peers around `DATABASE_DEAD_PEER_SECONDS`.
- Worker threads busy past `longest_run + WORKER_LIVENESS_SLACK` fail service liveness
  (`liveness.py`).
