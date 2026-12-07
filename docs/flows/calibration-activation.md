# Select a calibration or restore the baseline

## Entry points

A platform administrator runs `activate_calibration --username U --plant-id P` with either
`--calibration-id C` to select a ready run or `--baseline` to restore factor 1. The command
prints the activation ID and the calibration ID or `baseline`.

## Sequence

```mermaid
sequenceDiagram
    actor A as Platform administrator
    participant C as activate_calibration command
    participant DB as PostgreSQL
    A->>C: Select a run or restore the baseline
    C->>DB: operator_scope resolves user and active plant
    C->>C: authorize_change(Platform(user), ...)
    alt Platform role refused
        C-->>A: platform_admin_required before any row lock
    else Authorized
        C->>DB: Lock tenant, region and plant
        opt Select a run
            C->>DB: Lock the run scoped to the plant
            C->>C: Check activation_blocker
        end
        alt Blocker
            C-->>A: Refuse selection
        else Selection permitted
            C->>DB: set_automation_state writes changed settings and event
            C->>DB: record_activation writes changed selection and event
            C-->>A: Print activation and selection
        end
    end
```

## Data

| Table | Read or written |
| --- | --- |
| `accounts_tenant`, `regions_region` | Lock the workspace and active region. |
| `plants_plant` | Lock the plant, read `current_configuration_id` and update `automatic_calibration_enabled`, `automatic_calibration_enabled_by_id` and `next_calibration_check_at`. |
| `plants_plantconfiguration`, `connections_sitebinding`, `connections_provideraccount` | Read the current technical details and verify the binding and account. |
| `plants_calibrationrun` | Lock the selected run and check `configuration_id`, `capacity_id`, `binding_id`, `status`, `factor`, `result` and pinned evidence. |
| `plants_calibrationactivation` | Read the current selection for the incumbent check. Append `plant_id`, `configuration_id`, `calibration_id` and `actor_id` when the selection changes. A baseline row has a null `calibration_id`. |
| `plants_plantevent` | Write `calibration_activated` or `calibration_reset` for a new selection, and `calibration_automation_enabled` or `calibration_automation_disabled` for a settings change. |

## Authorization

The command requires an active staff superuser. The platform role check precedes every row lock.
Calibration selection has no customer route or screen. The recorded enabler is audit data.

## Failure paths

The command reports domain refusals as `Activation refused: <code>.` The activation policy
supplies these reasons and messages.

| Code | Message |
| --- | --- |
| `configuration_changed` | This calibration was calculated for earlier technical details. Calculate a new calibration. The same refusal applies to a calculation pinned to an earlier capacity revision. |
| `production_source_changed` | The source of the actual production changed after this calibration was calculated. Calculate a new calibration. |
| `outage_history_changed` | Outages in its period changed after this calibration was calculated. Calculate a new calibration. |
| `incumbent_changed` | The calibration in use changed after this one was calculated. Calculate a new calibration. |
| `calibration_not_activatable` | Only a calculated calibration that was checked on test days can be used. |

A missing configuration returns `configuration_unavailable`. Unusable current technical details
return `configuration_changed` before the run is considered. A held lock that reaches the lock
timeout returns `Workspace busy; retry.` A run outside the plant's scope is reported as
`Calibration C not found.`

## Rules and invariants

- Lock order is tenant, region, plant and then the selected run. Restoring the baseline needs
  only the first three locks.
- Selecting a run enables automation. Restoring the baseline disables it. Selecting a run
  already in use returns the existing activation. Both operations use the same state writer as
  [automatic calibration](calibration-automation.md).
- Manual selection and automatic promotion share `activation_blocker`. The policy checks the
  current configuration, production identity, exclusions, incumbent and fit evidence. See the
  [calculation contract](../IRRADIANCE.md) for fit and evaluation rules.
- Existing forecast issuances retain their factor. Background forecast and actuals composition
  read the selection for the matching configuration.

## Tests

`tests/test_calibration_ownership.py` and `tests/test_plant_commands.py` cover operator access
and command results. `tests/test_calibration_activation_policy.py`, `tests/test_refusal_answers.py`,
`tests/test_plant_operations.py`, `tests/test_incident_calibration.py` and
`tests/test_settlement_calibration.py` cover blockers, concurrency and preserved selections.
