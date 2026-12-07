# Create a synthetic demo plant locally

A developer runs `pyracast fixture_demo --username <administrator>` against a local debug database. The command creates or resumes a demo workspace without members, validates and approves its plant and collects the first fixture forecast in the same process. It prints the console workspace path so the developer can start a support visit. The plant's Forecast can be empty until an eligible issue exists.

## Entry points

- Command `fixture_demo` (`src/pyracast/forecasts/management/commands/fixture_demo.py` `Command.handle` and `run_demo`, started through `pyracast.cli.main`). Option `--username` (required). Actor: a developer with an active staff superuser account, as `bootstrap_admin` creates it. The printed `/admin/workspaces/<id>/` links to the [support visit](support-visit.md) entry form.
- Documented only in `README.md` section "First administrator and demo", after `bootstrap_admin`; the command itself never checks MFA. Steps in order: `submit_region`, `create_plant`, `create_account`, a direct `SiteBinding` insert with a `binding_configured` audit event (`_binding`; `configure_binding` refuses a region that never had a site), `validate_binding`, `approve_region`, `collect` (`submit_region` in `src/pyracast/regions/operations.py`; `create_plant` in `src/pyracast/plants/operations.py`; `create_account` in `src/pyracast/connections/operations.py`; `validate_binding` in `src/pyracast/forecasts/validation.py`; `approve_region` in `src/pyracast/plants/approval.py`; `collect` in `src/pyracast/forecasts/jobs/collect.py` with the plant publication hooks `PUBLICATION` of `src/pyracast/plants/publication.py`), with `FixtureProvider` (`src/pyracast/providers.py`) and `calculate` (`src/pyracast/calculation.py`).

## Sequence

```mermaid
sequenceDiagram
    actor Dev as Developer
    participant C as fixture_demo
    participant O as Operations
    participant J as forecasts.jobs
    participant DB as PostgreSQL
    Dev->>C: "fixture_demo --username u"
    opt DEBUG is off
        C-->>Dev: "CommandError, PYRACAST_DEBUG=1 required"
    end
    opt no active staff superuser with that name
        C-->>Dev: "CommandError, create an active staff superuser first"
    end
    C->>DB: "begin, lock the user row, find or create a memberless tenant"
    C->>O: "submit_region unless the workspace already has the location"
    O->>DB: "lock Tenant, check location free, insert Region, AuditEvent region_created"
    C->>O: "create_plant unless the location has one"
    O->>DB: "lock Region, insert Plant, PlantSubmission, PlantEvent"
    C->>DB: "commit workspace, location and plant together"
    C->>O: "create_account and a direct SiteBinding insert unless the region has a binding"
    O->>DB: "get_or_create ProviderAccount, insert SiteBinding, AuditEvents"
    C->>O: "validate_binding with FixtureProvider unless validated"
    O->>DB: "RequestAttempt, binding validated, AuditEvent"
    C->>O: approve_region
    O->>DB: "lock Region, account and plants, Region approved, PlantConfiguration, CollectionJob for tomorrow, AuditEvent, approval mail intent"
    opt job not yet succeeded
        C->>J: "collect(job, FixtureProvider, calculate, hooks=PUBLICATION)"
        J->>DB: "claim lease, RequestAttempt, ForecastSnapshot, ForecastResult, ForecastIssuance"
    end
    opt a step refused, or the job did not succeed
        C-->>Dev: "CommandError, rerun the command"
    end
    C-->>Dev: "prints /admin/workspaces/T/"
```

## Data

| Table | R/W | What |
| --- | --- | --- |
| `auth_user` | R | The named active staff superuser. The row stays locked until workspace, location and plant preparation commits |
| `accounts_tenant`, `accounts_membership` | R/W, R | Find or create a memberless tenant named "Fixture demonstration (user `<id>`)" |
| `regions_region` | R/W | Location "Synthetic Ankara", then status approved with the approved binding |
| `plants_plant`, `plants_plantsubmission`, `plants_plantconfiguration`, `plants_plantevent` | R/W | Plant "Synthetic plant" (1 MW DC); approval activates it as configuration revision 1 on the binding |
| `connections_provideraccount` | R/W | Global account `fixture` / `fixture-demo` (get-or-create, quota 10, no key) |
| `connections_sitebinding` | R/W | Binding `synthetic`, 1000 kW, marked validated |
| `forecasts_collectionjob` | R/W | One `forecasts` job, `scheduled_for` the approval time, `target_date` tomorrow local, ends `succeeded` |
| `forecasts_requestattempt` | W | Two attempts, validation and forecast, both counted against the account's daily quota |
| `forecasts_forecastsnapshot`, `forecasts_forecastresult` | W | 30-minute fixture intervals and the calculated payload flagged `synthetic_fixture` |
| `plants_forecastissuance` | W | The plant's archived forecast, when its configuration is older than the snapshot |
| `regions_auditevent` | W | `region_created` (only when the region is new), `provider_account_created` (only when the global account is new), `binding_configured`, `connection_validated`, `approved` |

## Authorization

- Command: the `settings.DEBUG` gate and `is_platform_admin` (active, staff and superuser), both in `Command.handle`. `create_account`, `validate_binding` and `approve_region` use `require_platform_admin`. `submit_region` and `create_plant` run with `Platform(user)` and take their normal workspace locks.
- Database: `provideraccount_encrypted_api_key_chk` lets a `fixture` account have an empty key. No HTTP route accepts the fixture provider; the development command and the container smoke use it.
- Fixture provider gate: `settings.PYRACAST_FIXTURE_PROVIDER` is on with `PYRACAST_DEBUG=1` or `PYRACAST_FIXTURE_PROVIDER=1`. Without it `create_account` refuses a fixture account ("Fixture accounts are available only in development.") and `providers.adapter_for` refuses a fixture binding (`ProviderError("fixture_provider_disabled")`). `deploy/compose.yaml` pins it to `"0"` for every application container; only `deploy/compose.smoke.yaml` sets `"1"` on `api` and `worker`, where `deploy/smoke.sh` creates its own fixture account; `deploy/host_secrets.py set` refuses it for the runtime secret. The deployment check `accounts.E006` (`check --deploy`) refuses it outside debug.

## Failure paths

| Condition | Result |
| --- | --- |
| `PYRACAST_DEBUG` is not `1` | `CommandError` "Fixture demonstration requires PYRACAST_DEBUG=1." |
| User unknown, inactive, not staff or not superuser | `CommandError` "Create an active staff superuser first." |
| A step refuses (`ValidationError`, `PermissionDenied`, `QuotaExceededError`): the location used by a region of another name, the existing `fixture-demo` account disabled or out of today's quota | `CommandError` "Fixture demonstration stopped: ..." |
| `collect` returns `False` and the job is not `succeeded` (retry, stale, running elsewhere) | `CommandError` "The demo collection ended as `<status>`; run the command again." |
| `collect` returns `False` but the job succeeded meanwhile | The path is printed |
| Interrupted run | Rows written so far stay; a rerun resumes from them |

## Rules and invariants

- Workspace, location and plant preparation share a transaction under the named user's row lock. The command checks for members while holding the candidate workspace's lock and skips occupied namesakes. Binding, approval and collection use their own transactions. A rerun resumes the existing work and prints the same console path.
- `approve_region` sets `target_date` to tomorrow in the region zone. The command collects a fixture snapshot and archives the resulting forecast. The Forecast screen requires an eligible method issue.
- The job's `scheduled_for` is the approval time. `claim` accepts it because `available_at` is not in the future and no schedule row exists, so no later slot supersedes it unless a default collection time passes between approval and collection.
- The result is an ordinary approved region: `enqueue_due` (flow `forecast-collection-scheduling`) schedules it and `adapter_for` returns `FixtureProvider`, so a running dispatcher keeps producing fixture forecast and nightly `estimated_actuals` jobs, spending the account's quota of 10 per UTC day.

## Tests

- `tests/test_fixture_demo.py`: the debug gate and staff superuser requirement, the console support entry, complete `ForecastResult`, `ForecastIssuance`, same path on rerun, resumption after interruption, namesake selection and command refusals.
- `tests/test_fixture_demo_concurrency.py`: two overlapping commands reuse one memberless workspace, location and plant.
- `tests/test_fixture_provider_gate.py`: the gate on account creation and on `adapter_for`; `tests/test_deployment_checks.py` and `tests/test_host_contract.py`: `accounts.E006` and the compose pins.
- `test_fixture_workflow_and_freshness` in `tests/test_api.py` pins the equivalent API route with `FixtureProvider`.
- Gaps: viewer membership, disabled accounts, audit events, the approval mail intent and a browser scenario.
