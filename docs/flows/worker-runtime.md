# Worker processes, RabbitMQ broker and graceful shutdown

A supervisor (systemd-managed Compose in production, `scripts/dev.py` locally) starts worker processes that consume Dramatiq messages from RabbitMQ and run the job actors. Each message carries a database id. Provider revalidation also sends its lease. PostgreSQL owns attempts, retries and five-minute leases, so a lost or duplicated message does not change the outcome. A signal or a stop file makes the worker stop consuming, drain active jobs and close the broker before exiting.

## Entry points

- Command `worker` (`src/pyracast/orchestration/management/commands/worker.py` `Command.handle`) runs as `pyracast worker` through `src/pyracast/cli.py` `main` or locally as `python -m django worker`. The CLI defaults to `pyracast.settings` and Compose uses `pyracast.production`. The command takes `--threads` (default 4), `--queues` and `--stop-file`. The queue choices are `default`, `calibration`, `epias`, `method`, `retrospective`, `outages` and `notifications`. The default includes every queue except `notifications`.
- `src/pyracast/background/broker.py` `make_broker` and `src/pyracast/shutdown.py` `shutdown_control`, both shared with `dispatch`.
- `orchestration.kinds.KINDS` registers actors through `background.actor.job_actor` with `max_retries=0`. The actors are `collect_forecast` (queue `default`, `forecasts/runtime.py` `deliver`), `calibrate_plant` (`calibration`, `plants/runtime.py` `deliver_calibration`), `collect_first_kgup`, `discover_first_kgup`, `look_up_eic` and `refresh_settlement_directory` (`epias`), `load_weather_history` (`retrospective`), `collect_epias` (`epias`, `metering/runtime.py` `deliver_epias`), `revalidate_provider_account` (`default`, `forecasts/revalidation.py` `deliver_revalidation`), `issue_method_forecast` (`method`), `compute_retrospective_unit` (`retrospective`), `detect_outages` and `evaluate_outage_shadow` (`outages`), `send_forecast_reminder` and `send_outbound_mail` (`notifications`, `notifications/runtime.py` `deliver_notification`, `deliver_outbound_mail`). Each deliver function opens fresh database connections and closes them (`background.actor.fresh_connections`). See [provider credential recovery](provider-credential-recovery.md), [shadow forecasts](method-issues.md) and [past-day calculations](retrospective-values.md).
- The weather-history, collection, EPIAS, calibration, revalidation, shadow forecast, past-day, outage detection and outage evaluation actors have a 210 s Dramatiq time limit (the five-minute lease less a 90 s margin). The reminder and outbound mail actors can finish an exchange once they write a transmit marker.
- In `deploy/compose.yaml`, `worker` runs one thread on `default calibration epias method retrospective outages` and the mailer runs one thread on `notifications`. Both use `restart: on-failure:5` and `stop_grace_period: 660s`, have no health check, and wait for healthy `postgres` and `rabbitmq`. The broker uses the digest-pinned image from `deploy/rabbitmq/Dockerfile`, `broker.env`, no published port, a 60 s grace period and the `rabbitmq-diagnostics -q check_running` health check.
- Local: `scripts/dev.py start` launches `worker` (4 threads) and `mailer` (2 threads, `--queues notifications`) with `--stop-file .dev/<role>.stop` after deleting a stale marker; `stop` calls `stop_cooperatively`. `ensure_dependencies` starts the dev broker through `scripts.start_rabbitmq`, which CI also runs on Windows with `--ephemeral`. Only `dispatch` (flow `dispatcher-cycle`) sends messages.

## Sequence

```mermaid
sequenceDiagram
    participant S as Supervisor
    participant W as worker Command
    participant C as shutdown_control
    participant Q as RabbitMQ
    participant A as Actor on a worker thread
    participant D as PostgreSQL
    S->>W: "pyracast worker --queues ..."
    W->>C: "install SIGINT and SIGTERM handlers"
    opt stop already requested
        W-->>S: "return, exit 0, no broker created"
    end
    W->>W: "make_broker, register_actors (no connection yet), emit process_boot to arm the time limit"
    W->>Q: "Worker.start: consumers connect, declare and consume only the --queues set"
    loop each delivery
        Q->>A: job id
        A->>D: "close_old_connections, then the domain operation"
        A->>D: "connections.close_all (finally)"
        alt exception escaped the actor or the time limit fired
            A-->>Q: "Retries exceeded, nack to the .XQ dead-letter queue"
        else returned normally
            A-->>Q: ack
        end
    end
    S->>C: "SIGTERM or stop file"
    C-->>W: "shutdown.wait returns"
    W->>Q: "Worker.stop (600 s): join workers, join consumers, requeue buffered messages"
    W->>Q: "broker.close (finally)"
    W-->>S: "exit 0"
```

## Data

| Table | R/W | What |
| --- | --- | --- |
| `forecasts_collectionjob`, `connections_sitebinding`, `connections_provideraccount` | R | `forecasts.runtime.deliver` loads the job, binding and provider account to pick the adapter before `collect`. |
| Job tables of the owning flows | R/W | `forecasts.jobs.collect`, `plants.training.run_calibration`, `metering.jobs.run_epias_job`, `notifications.jobs.process_notification`, `notifications.outbox.send_outbound_mail` and `forecasts.revalidation.revalidate_account` claim and update `forecasts_collectionjob`, `plants_calibrationrun`, `metering_epiascollectionjob`, `notifications_notificationdelivery`, `notifications_outboundmail` and the lease `connections_provideraccount.revalidation_due_at`. |
| `method_forecasts_methodslotjob`, `plants_methodissue` | R/W | The [shadow forecast actor](method-issues.md) commits day-ahead issues under the slot lease, then commits the same-day issue with the final job status under that lease. |
| `method_forecasts_retrospectiveunit`, `method_forecasts_retrospectiverequest`, `plants_methodissue` | R/W | The past-day actor rechecks live priority at claim and clears the reservation. It stores one result or refusal under its lease. |
| `incidents_outagedetectionscan`, `incidents_outagecandidate`, `incidents_outagecandidateevidence`, `method_forecasts_outageshadowsample` | R/W | The [outage actors](outage-management.md) claim and update scan checkpoints, candidate evidence and paired evaluation samples. |
| RabbitMQ queues | R/W | Per queue name a durable queue plus `.DQ` (delay) and `.XQ` (dead letter, 7-day TTL), declared lazily when a consumer or publisher first uses it. |

## Authorization

- No user context. Authority is the process environment: `runtime.env` (database role, `PYRACAST_RABBITMQ_URL=amqp://pyracast:<password>@rabbitmq:5672/%2F`) and `broker.env`, both written as 0600 files under `/run/pyracast` by `deploy/runtime_secrets.py`. Every `x-process` service loads `runtime.env`, including `api` and `migrate`.
- `broker.env` carries `RABBITMQ_DEFAULT_USER=pyracast` and `RABBITMQ_DEFAULT_PASS`; the broker is reachable only on the Compose `application` network. Without `PYRACAST_RABBITMQ_URL` only development (`PYRACAST_DEBUG=1`) falls back to `guest@127.0.0.1`; elsewhere `make_broker` raises `ImproperlyConfigured` and the deployment check (`check --deploy`, `background.E001`) reports it.
- Tenant checks live in the operations the actors call, not in the runtime. The message id is trusted as is.

## Failure paths

| Condition | Result |
| --- | --- |
| `--threads` below 1, or a `--queues` value outside the choices | `CommandError` or argument error, exit non-zero before any broker is created |
| Stop file exists or signal arrives after handlers are installed, before start | Silent return, exit 0, no broker created |
| Broker URL missing or blank outside development | `ImproperlyConfigured` at start, no process |
| Broker unreachable at start or later | Process stays up: each consumer logs a critical error and restarts every 3 s; nothing is consumed meanwhile |
| A claim waits out `lock_timeout` or loses a deadlock | The delivery ends normally, no dead letter: `background/claims.py` logs `job_claim_contended kind=<actor> job_id=<id> error_type=<LockNotAvailable or DeadlockDetected>` at WARNING, the claim's transaction rolled back; the row is left as it was, and its dispatcher publishes it again by its own rules while it stays eligible (a waiting row or an expired lease) |
| Actor raises (deleted job row, unsupported provider, a lock error after the claim that the operation does not handle itself, any other database error, database down) or runs past its time limit | Dramatiq logs "Failed to process message ... unhandled exception" and "Retries exceeded", nacks to `.XQ`; the row keeps what the operation committed and the dispatcher re-sends it while it stays due (an unsupported provider dead-letters every cycle) |
| Worker killed (SIGKILL, power, grace expired) | Unacked messages return to the queue; a `running` or `sending` row is reselected after its lease expires |
| `Worker.stop` raises | Exception propagates, `broker.close` still runs, exit non-zero, Compose restarts it (up to 5 times) |
| Restart budget exhausted | Container stays down until `deploy/watchdog.py` restarts it (only while `pyracast.service` is active, no release is blocked and the release lock is free) |
| Dev stop does not finish in 660 s, or (no matching `--stop-file`) `wait_for_jobs` still sees `running`/`sending` rows after 600 s | `RuntimeError`; the process and its identity are kept. Without jobs, `terminate_tree` hard-stops a process lacking the marker |

## Rules and invariants

- Clock order, all derived in `background.deadlines`: time limit 210 s, lease 5 min, drain up to 600 s per join phase (`Worker.stop(timeout=DRAIN)`; a mail actor can run its lease, which also covers a reminder's preparation, plus a 5 minute exchange), Compose grace 660 s, systemd stop 960 s. The 60 s margin holds only if consumers join promptly after the workers. `deploy/install-release.sh` stops the dispatcher, then `worker notifications`, each with `-t 660`, before starting `rabbitmq`.
- Graceful stop is cooperative: the handler only sets a flag and `shutdown.wait` polls every 0.1 s, so no exception is injected into database work. The dev launcher's `terminate()` is a hard kill on Windows, so the stop file is its only graceful path. A second signal during the drain only sets the same flag, so only the supervisor timeout ends a stuck drain.
- Every worker registers all fifteen actors and consumes the queues selected by `--queues`. Production has a dedicated mail process and one shared thread for `default`, `calibration`, `epias`, `method`, `retrospective` and `outages`. Both outage actors defer claims when their five-minute lease would intersect the live forecast window.
- Dramatiq prefetches `min(2 x threads, 65535)` messages per queue. Prefetched messages hold no lease until claimed and are requeued on stop. Each deliver function closes every connection after its message, so `CONN_MAX_AGE` (60 s) has no effect in workers.
- The dispatcher can resend a due or lease-expired id. Past-day publication also waits for the reservation to expire. Claim leases and idempotent writes handle duplicate deliveries.
- Dramatiq's `TimeLimit` starts only on `process_boot`, which `Worker.start` never emits; the command emits it, as the `dramatiq` CLI does.

## Tests

- `tests/test_worker_runtime.py`: the time limit of each actor, the ten-minute drain, a missing broker URL (production process and deployment check), the development fallback, queue depth limits per queue and an unreadable depth. `tests/test_deadline_ladder.py`: the bounds and their relations.
- `tests/test_runtime.py`: worker arguments and queue selection, `--threads 0`, interrupt, broker close after a failing stop, handler restore, existing stop file, `make_broker` parameters and failover URLs.
- `tests/test_shutdown.py` (unit) and `tests/test_shutdown_process.py` (real subprocess, stub broker, worker and dispatch: active job finishes, then broker closes; the SIGTERM variant is skipped on Windows).
- `tests/test_claim_contention.py`: each kind's delivery behind a lock held by a second connection ends without claiming; other database errors still raise.
- `tests/test_dev_launcher.py`: cooperative stop, timeout keeps identity, foreign marker path, `wait_for_jobs` drain.
- `tests/test_live_queue.py`, `tests/test_calibration_runtime.py`, `tests/test_metering_runtime.py`, `tests/test_notifications_runtime.py`: real RabbitMQ delivery and redelivery, skipped unless `PYRACAST_LIVE_QUEUE=1`, which CI sets on Ubuntu (Docker RabbitMQ) and on both Windows shards (`scripts.start_rabbitmq` writes it to `GITHUB_ENV`); their other tests use stub brokers.
- `tests/test_deployment_watchdog.py` (recovery of exhausted workers, Compose mocked) and `deploy/smoke.sh` (idle stop with `stop -t 30`).
- `tests/test_operations_contracts.py`: every actor queue is consumed by exactly one Compose worker service and equals the `--queues` choices; the installer drains every long-running application service, workers included, with a timeout at least its Compose stop grace period.
- Gaps: nothing asserts the Compose `rabbitmq` definition. No test covers `deliver` with a deleted job or unsupported provider, a dead-lettered message or the 660 s grace. No UI, so no Playwright coverage.
