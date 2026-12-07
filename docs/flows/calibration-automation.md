# Schedule and promote calibration in the background

Preparation needs a current provider binding, a dated capacity and enough matched measurements. The background run has no requesting user when the evidence comes from the connected meter or an imported file. A calibration requested by a platform administrator records that administrator. Production collection can run on an approved plant before it has a provider binding.

## Entry points

- `calibration_automation --username U --plant-id P (--on | --off)` changes the setting and
  prints the result.
- The dispatcher's calibration phase calls `prepare_due_calibrations` and
  `prepare_requested_calibrations`, then publishes pending or lease-expired runs.
- After a fit or another terminal transition, the worker's follow-up attempts promotion and
  requests preparation. See [calibration runs](calibration-run.md).

## Sequence

```mermaid
sequenceDiagram
    actor A as Platform administrator
    participant C as calibration_automation command
    participant DB as PostgreSQL
    participant D as Dispatcher
    participant W as Worker
    A->>C: Turn automation on or off
    C->>DB: operator_scope resolves user and active plant
    C->>C: authorize_change(Platform(user), ...)
    alt Platform role refused
        C-->>A: platform_admin_required before any row lock
    else Authorized
        C->>DB: Lock tenant, region and plant
        C->>DB: set_automation_state writes changed settings and event
        opt Enabling
            C->>DB: Lock latest run and read flag under plant lock
            C->>DB: Check activation_blocker for an eligible ready candidate
            C->>DB: record_activation writes selection and event, or record skip
            C->>DB: request_preparation
        end
        C-->>A: Print resulting setting
    end
    D->>DB: Lock tenant, region and plant for due checks and requests
    D->>DB: Recheck daily slot and flag, or recheck preparation request
    D->>DB: Prepare a run, or lock and consider an undecided candidate for a request
    D->>W: Publish pending and lease-expired runs
    W->>DB: Lock tenant, region, plant and run for terminal transition
    W->>DB: Read flag under plant lock before promotion
    opt Automation enabled
        W->>DB: Check run and activation_blocker, then record_activation or record skip
    end
    W->>DB: request_preparation
```

## Data

| Table | Read or written |
| --- | --- |
| `accounts_tenant`, `regions_region` | Row locks and active-region check. |
| `plants_plant` | Lock the plant and update `automatic_calibration_enabled`, `automatic_calibration_enabled_by_id` and `next_calibration_check_at`. Durable requests use `calibration_preparation_due_at` on the same row. |
| `plants_plantconfiguration`, `connections_sitebinding`, `connections_provideraccount` | Read the current technical details, binding and account. |
| `plants_calibrationrun` | Create pending runs and read the latest candidate's `configuration_id`, `status`, `assessment`, `result`, `dataset_manifest` and `comparison_activation_id`. |
| `plants_calibrationactivation` | Read the incumbent and append the promoted run with a null `actor_id`. |
| `plants_plantevent` | Write `calibration_automation_enabled`, `calibration_automation_disabled`, `calibration_scheduled`, `calibration_automatically_activated` and `calibration_automatic_skipped`. Prior decisions and failure counts are read when handling a request. |

## Authorization

The command requires an active staff superuser and checks the platform role before any row lock.
There is no customer route or screen. The plant flag alone authorizes automatic promotion. The
recorded enabler is audit data and does not participate in the decision.

## Failure paths

| Condition | Result |
| --- | --- |
| Enable without usable current technical details | The command reports `configuration_unavailable` or `configuration_changed`. |
| Lock timeout | The command reports `Workspace busy; retry.` |
| Enabled candidate fails a check | Write `calibration_automatic_skipped` with `configuration_changed`, `candidate_<status>`, an [activation blocker](calibration-activation.md#failure-paths), or a promotion reason. |
| Promotion policy rejects a fit | Reasons are `insufficient_automatic_evaluation`, `insufficient_current_source_validation`, `stale_automatic_evaluation`, `derating_suspected`, `awaiting_new_holdout_days`, `invalid_incumbent_comparison` and `incumbent_improvement_below_margin`. |
| Worker or requested promotion raises | Roll back the promotion savepoint and record `promotion_failed`. A preparation request can retry an undecided candidate after an hour and gives up after three recorded promotion failures. |
| Daily preparation raises | Defer the daily slot to the next local day and record `preparation_failed` while automation is enabled. Other plants can proceed. |

## Rules and invariants

- Lock tenant, region, plant and then run when needed. The worker also locks the provider
  account at publication. Read the promotion flag under the plant lock.
- Enabling records the operator, sets the next check to the start of the next local day and
  requests preparation. It immediately considers the latest ready run of the current configuration
  when it differs from the current selection and no run is open. Missed daily slots collapse
  into one check and concurrent scans advance it once.
- Promotion needs an evaluated fit, at least 30 valid days, seven distinct holdout dates and
  eligible current-source evidence. The latest holdout may be at most seven days old and the
  earliest at most fourteen. Against a calibrated incumbent, all seven days must be newer than
  its holdout. Suspected derating blocks promotion except for identity recovery. Interval and
  daily mean absolute error must both improve by at least one percent.
- The state writer records changes with cause `toggle`, `manual_activation` or `reset`. An
  unchanged setting and actor add no state-change event. Technical revisions and workspace
  administrator reassignment preserve the flag, enabler and next check.
- `--off` clears the flag, enabler and next check while keeping the current activation. A run
  finishing ready after `--off` completes without promotion or a skip event.

## Tests

`tests/test_calibration_automation.py` covers the schedule, promotion gates, concurrent daily scans
and stopping a ready worker from promoting after the switch is off.
`tests/test_calibration_requests.py` and `tests/test_dispatch_isolation.py` cover failure and retry.
`tests/test_calibration_ownership.py` and `tests/test_plant_commands.py` cover operator access.
