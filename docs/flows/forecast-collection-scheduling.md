# Forecast collection scheduling and publishing of due jobs

The `pyracast dispatch` loop (every 30 s in production) runs the `collection` phase. It creates slot-unique `CollectionJob` rows per approved region: inside the local night window the daily history job, then, when the 05:40 UTC forecast moment is due, the job for the latest due morning and its intraday estimated-actuals pair. It then sends up to 100 due job ids, oldest `available_at` first, to the `collect_forecast` Dramatiq actor. Execution (claim, fetch, publish) is the `forecast-collection-execution` flow.

## Entry points

- Command: `src/pyracast/orchestration/management/commands/dispatch.py` `Command.handle` -> `orchestration/dispatcher.py` `run`, whose `phases` run `method`, `notifications`, `collection`, `calibration`, `retention`, `metering` in this order, once or with `--loop --poll-seconds` (default 30). Between cycles it publishes outbound mail every 2 s. Production: `deploy/compose.yaml` (`--poll-seconds 30`, heartbeat file).
- Phase: `forecasts.runtime.dispatch_collections(actor, now, held_back=...)` uses the same cycle cutoff as the method phase. `forecasts.scheduler.enqueue_due(now)` schedules per region using `collection_gate`, `forecast_timing` and `nightly_window`. `forecasts.jobs.ready.pending_job_ids` selects the ready jobs with the dispatcher-supplied hold.
- Inputs created elsewhere: `plants/approval.py` `approve_region` (the first job) and follow-up history jobs from `forecasts/jobs/publish.py` `publish` (execution flow). No screen, endpoint or user actor.

## Sequence

```mermaid
sequenceDiagram
    participant C as dispatch command
    participant R as dispatch_collections
    participant S as enqueue_due
    participant D as PostgreSQL
    participant Q as RabbitMQ
    C->>R: "collection phase"
    R->>S: "enqueue_due(now)"
    loop "each approved, not trashed region"
        S->>D: "BEGIN, lock region row, read binding and its approval job"
        alt "collection_gate refuses: ineligible binding or missing approval job"
            S->>D: "COMMIT, nothing created"
        else "collecting"
            opt "now inside local 00:00 to 09:00"
                S->>D: "get or create history job, revive stale ones"
            end
            opt "the 05:40 UTC slot is due since approval and allowed by the quota"
                S->>D: "mark older pending and retry forecast jobs stale"
                S->>D: "get or create latest slot job, revive if stale"
                opt "now within 30 min of the slot"
                    S->>D: "get or create paired estimated_actuals job"
                end
            end
            S->>D: "COMMIT"
        end
        Note over S: "a region that raises is logged with its origin and remembered, the loop continues"
    end
    S-->>R: "ids (discarded), or CollectionSchedulingError with the failed region ids after the loop"
    R->>Q: "queue depth, skip publishing at 1000 or more"
    R->>D: "pending_job_ids(now, held_back=...), max 100, oldest first"
    R->>Q: "actor.send(job_id) for each id"
    R-->>C: "PhaseOutcome: published count and failure code"
    C->>D: "record DispatcherStatus with duration and published count (a failed write is only logged)"
```

## Data

| Table | R/W | What |
| --- | --- | --- |
| `regions_region` | R | Approved, not trashed regions; `FOR UPDATE` row lock per region; `approved_binding`, `revision`, `timezone` |
| `connections_sitebinding` | R | `validated_at`, `region_revision`, `validated_credential_revision` |
| `connections_provideraccount` | R | `enabled`, `authorized_at`, `credential_revision`, `daily_quota` (determines whether the morning forecast is scheduled), `request_blocked_until` (publishing) |
| `forecasts_collectionjob` | R/W | Slot jobs via `get_or_create`; `status` moves to `stale` or back to `pending` |
| `forecasts_forecastsnapshot` | R | Only to skip reviving history jobs that already have a snapshot |
| `forecasts_dispatcherstatus` | R/W | Per-phase attempt, success, error code, duration and published count, upserted by the dispatcher (`update_or_create`); no `RequestAttempt` here, quota is reserved at execution |

## Authorization

None. A system process with direct database access and no tenant context. Scope is "approved and not trashed" plus `scheduler.collection_gate`: `validated_at` set, `binding_is_current` (region approved, same revision and binding; account enabled and authorized; credential revision validated), and an approval forecast job present. `claim` rechecks whether the binding and collection moment are eligible.

## Failure paths

| Condition | Result |
| --- | --- |
| Naive `now` | `ValidationError` for direct callers of `enqueue_due`; `dispatch_collections` always passes an aware `now` |
| One region raises (lock wait over 5 s, DB error) | That region rolls back and `collection_region_scheduling_failed region_id=<id> error_type=<class> origin=<location>` is logged; others continue; after the loop `CollectionSchedulingError` carries the failed region ids |
| `enqueue_due` raised | `dispatch_collections` closes unusable connections, still sends pending ids and returns the published count with `collection_regions_failed:<count>` (or the class name of any other error, logged as `collection_scheduling_failed`) |
| Queue holds 1000 or more messages | `publication_skipped` is logged and nothing is sent; the ids stay due in the database |
| Broker or `pending_job_ids` fails | `collection_publish_failed` is logged with the count sent so far; the outcome keeps an earlier scheduling code, otherwise records the class name; ids already sent stay sent, the rest stay due |
| Phase failed | The dispatcher logs `dispatch_phase_failed` for a raising phase, stores the failure code in `DispatcherStatus.last_error` (unhealthy in `delivery_health`), runs the remaining phases; a phase whose items failed stores `items_failed:<n>`; one-shot mode ends with `CommandError`. If recording the status itself fails, the row stays unchanged, `dispatch_monitoring_failed` is logged, later phases still run and one-shot mode also ends with `CommandError` |
| No approval job or a stale binding | The region is skipped. Claim closes queued jobs that are no longer eligible. |

## Rules and invariants

- Idempotency: `collectionjob_binding_endpoint_scheduled_for_uniq` (binding, endpoint, `scheduled_for`; forecasts and estimated-actuals jobs only, imports and scaled copies take their slot from their source) plus the region row lock. Repeated or concurrent dispatchers create no duplicates.
- Only the latest slot of yesterday and today is scheduled, so a long outage collapses to one job. A newer slot marks older `pending` and `retry` forecast jobs `stale` (`forecast_superseded`); `running` jobs are untouched. A stale job of the latest slot is opened again (`pending`, `last_error` cleared) unless its `last_error` is `quota_exhausted` (the binding's day bound) or `schedule_disabled`; those end the slot.
- The provider's scheduled forecast runs at 05:40 UTC. The binding's first created forecast job is its approval job and sets the start boundary for subsequent slots. The scheduler, claim and quota reservation share this timing. Plant forecasts and reminder preparation use the morning reference.
- One request per day is reserved for history. A daily quota of at least two allows the morning forecast. Quota one schedules nightly history only.
- Night window: local 00:00 (first valid half-hour if DST skips it) to 09:00, collecting the day before. One history job per local night with `retry_until` at the window end; an existing job with that deadline is reused. A stale history job of the window that saved no snapshot and can still be claimed before the window ends is revived (`pending`, `available_at` kept or moved to now, `last_error` cleared), unless a planned skip ended it (`NIGHT_FINAL_ERRORS`: provider day or the binding's day bound).
- The paired actuals job can be created and claimed before 06:10 UTC, thirty minutes after the slot. The dispatcher holds both provider jobs during the plant's forecast window, including a retry due at 05:55 UTC. Nightly history keeps its separate local window. Revival keeps `attempts`.
- Publishing is at-least-once and capped: each cycle resends the first 100 due ids ordered by (`available_at`, pk) without dedup, so a backlog drains over later cycles; `claim` (lease plus region lock) makes duplicates harmless. The actor has `max_retries=0`; retry policy lives in the database. `pending_job_ids` skips trashed regions, wakes throttled `retry` jobs once the account cooldown is cleared and republishes `running` jobs whose lease expired and whose `available_at` has passed.
- Forecasts and paired actuals for the current approval binding wait if scheduled between
  05:40 and 05:55 UTC while the morning job is pending, leased or able to retry by 05:55.
  The hold ends by the first catch-up check at 06:25 UTC. Nightly history follows its normal
  schedule.

## Tests

- `tests/test_jobs.py`: dedup and missed-slot recovery, unapproved or unvalidated binding, naive `now`, concurrent approvals.
- `tests/test_collection_dispatch_isolation.py`: pending ids sent after scheduler failure, contended region isolated. `tests/test_worker_runtime.py`: no publication into a queue 1000 deep. `tests/test_runtime.py`: schedule before send, repeated sends, command modes. `tests/test_dispatch_resilience.py`, `tests/test_dispatch_recovery.py`: command phases, failure codes and reconnect.
- `tests/test_collection_failures.py` (hundred oldest due jobs, revived slot job without its old outcome), `tests/test_collection_timing.py` (reopened latest slot, daily bound), `tests/test_revalidation_schedule.py` (approval slot), `tests/test_collection_resilience.py` (slot collapse, supersession), `tests/test_cutoff.py` (DST), `tests/test_collection_window.py`, `tests/test_nightly_solcast.py` (night window, revival), `tests/test_collection_history.py` (paired jobs, concurrent daytime schedulers, history revival keeps attempts), `tests/test_collection_calendar_windows.py` (durable same-slot pair).
- `tests/test_collection_after_method.py`: morning window hold, nightly history at 00:00 and scheduling across a cycle cutoff.
