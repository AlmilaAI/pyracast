# Audit trail: region, plant, security and administration events

The [support visit](support-visit.md) keeps entry and closure in `accounts_supportvisit`,
deduplicated reads in `accounts_supportread`, one per resource (the route without its workspace
prefix, IDs and final slash) and site, editing switches in `accounts_supportediting` and one row per
changing request in `accounts_supportchange` (method, resource, site), written by
`authorize_change` in the change's own transaction. The security log carries `support_entered`,
`support_read` (its `view` is the resource), `support_editing` (`reason` on or off),
`support_changed` (resource, method, site) and `support_closed` with IDs. An HTTP closure also
carries the client address. The entry line alerts the operator. Routes under a site are recorded
per site, the others per workspace. The change's effect stays in the records below with the
operator as actor; customers see that actor as Pyracast support.

Most mutating operations append their own record in the same transaction as their effect. Region and provider-account actions go to `AuditEvent`, plant activity (including worker decisions) to `PlantEvent`, workspace role changes to two ledgers, console workspace changes and the recipient-limit setting to Django's `LogEntry`, and authentication and refusal events only to a log line. Platform administrators read region and provider-account events in the operations console, and a plant's events beside its audit events on the plant page. An automatic promotion rule reads `PlantEvent` as data.

## Entry points

- Console readers: `pyracast.platform_admin.read_models.recent_activity_context` feeds the Overview (`GET /admin/`, `PlatformAdminSite.index` -> `overview_context`, `limit=8`, region and provider-account events) and the plant review page (`GET /admin/plants/{id}/`, `plant_review.plant` -> `review_context`, default five rows, that plant's events) through `regions/templates/admin/workspace/overview.html` and `src/pyracast/regions/templates/admin/regions/region/setup.html`.
- `plants.automation._undecided_candidate` reads promotion events to decide whether a ready candidate is still eligible.
- `AuditEvent` writers, only through `regions.audit.record_audit` (`AuditAction`, details declared per action): `regions.operations` (`submit_region`: `region_created`, listed in the console as "Plant sent for approval" (the console labels of `AuditAction` name plants: "Plant sent for approval again", "Plant not approved", "Plant renamed", "Plant moved to recycle bin", "Plant restored", "Forecast update times changed", "Forecast email updated"), `request_location_change`, `_move`, `reject_location_change`, `withdraw_location_change`, `_start_revision`, `configure_binding`), `plants.approval` (`approve_region`, `decide_review`, `resubmit_region`), `plants.operations._rename` (`region_renamed`), `forecasts.validation.validate_binding`, `connections.operations` (`create_account`, `replace_api_key`), `connections.recovery.clear_provider_cooldown`, `notifications.operations.configure_reminders`, `notifications.email_replacement.replace_confirmed_email`, `forecasts.historical_import.archive_reference` (the console upload and the `import_historical_reference` command), `forecasts.capacity_normalization.normalize_reference_capacity`, `trash` (`trash_region`, `restore_region`), the `fixture_demo` command (`_binding`: `binding_configured`). `regions.review.set_review_status` is the only writer of the review status.
- `PlantEvent` writers, only through `plants.events.record_plant_event`: `plants.operations` (`_save_configuration`, `save_locked_plant_parameters`, `_rename`), `plants.production_changes` (`change_production`, `import_observations`), `plants.activation.record_activation`, `plants.automation_state.set_automation_state`, `plants.calibration_runs` (`create_run`, `finish_run`), `plants.automation.record_automatic_skip`, `metering.operations` (`connect_epias`, `disconnect_epias`). Worker writers: `plants.preparation`, `plants.training` and `plants.automation` through those functions.
- Ledgers: `accounts.operations.remove_workspace_member` (`WorkspaceMemberRemoval`), `reassign_workspace_admin` and the acceptance of an administrator invitation (`accounts.invitations.accept_workspace_invitation`, actor the issuer) (`WorkspaceAdminChange`). `LogEntry`: `platform_admin.tenants` (console workspace creation and rename) and `notifications.operations.set_recipient_limit`.
- Security log: `pyracast.accounts.audit` owns the `SecurityEvent` vocabulary; `connect_security_events` (called from `AccountsConfig.ready`) maps the Django auth, allauth account, MFA and social signals in `SIGNAL_EVENTS`, and every other writer (`login_locked`, signed-in refusals in `api.errors` and `api.error_pages`, session expiry and revocation, invitation and membership changes, the `bootstrap_admin`, `reset_mfa` and `erase_account` commands, throttles) passes a `SecurityEvent` member. The `pyracast.security` logger writes to the file named by `PYRACAST_SECURITY_LOG_PATH` (`/proc/1/fd/1` in `deploy/compose.yaml`, so a `docker compose exec` command's lines reach the container log stream too), else stdout. In `infra/terraform/monitoring.tf`, `local.security_log_filter` selects them for the sink into the log bucket `pyracast-security` (kept 365 days; `_Default` keeps its own copy 30 days) and for the log-based metric by event with its alert policies.
- A refused passkey assertion at the second-factor step emits allauth's MFA failure signal when
  the attempted credential identifies a stored key of the account in that sign-in. Its receiver
  records `mfa_failed`. When the factor cannot be identified, the ceremony writes the same event
  directly with the known account ID or null and `authenticator_type=webauthn`. A missing
  challenge returns 409 even when the body cannot identify a factor for the audit record.
  A refused passkey confirmation records `reauthentication_failed` with `method=mfa`.
- Log lines: `pyracast.log_lines` (`LineFormatter`, `LineHandler`, `LineFileHandler`, `configure` as `LOGGING_CONFIG` in `pyracast.settings`) writes every application record, of `pyracast` and of every other logger through the root handler, and captured warnings, to stderr; stdout carries what a command prints and the security lines.
- Purge: `dispatch` command retention phase -> `trash.purge_expired` deletes events of expired regions and plants.

## Sequence

```mermaid
flowchart LR
    OP["Operation after authorize_change or require_platform_admin"] -->|"same transaction"| AE[("regions_auditevent")]
    OP -->|"same transaction"| PE[("plants_plantevent")]
    OP -->|"same transaction"| LG[("accounts ledgers and django_admin_log")]
    WK["Workers: calibration preparation and training, automation skip or promote"] -->|"same transaction, no actor check"| PE
    SIG["Account signals, refusals, invitation and membership changes, operator commands"] -->|"INFO line with JSON message, no row; change lines with the commit"| LOG["logger pyracast.security to the container stream"]
    LOG -->|"security_log_filter"| BKT[("log bucket pyracast-security, 365 days, and the security metric")]
    AE -->|"live regions and provider accounts, newest first"| CON["Admin console Recent activity"]
    PUR["dispatch retention: trash.purge_expired"] -->|"deletes region and plant rows"| AE
    PUR --> PE
```

## Data

| Table | R/W | What |
| --- | --- | --- |
| `regions_auditevent` | W by the writers above, R by console and admin browser | actor, `region` xor `provider_account` (`auditevent_target_chk`), `action` (`AuditAction`, `auditevent_action_chk`), `revision`, `details` declared per action, `created_at`. Region events carry the region revision, account events the credential revision |
| `plants_plantevent` | W by plant operations and workers, R by the automation rules, the plant page's Recent activity and admin browser; D by purge | plant, nullable actor (null for system decisions), `action` (`PlantEventAction`, `plantevent_action_chk`), declared JSON `details`, `created_at`. The record browser reads only the detail keys allowed for the action |
| `accounts_workspaceadminchange` | W; R in the admin browser | tenant, actor, new and nullable previous administrator |
| `accounts_workspacememberremoval` | W; R in the admin browser and the workspace page | tenant, actor, removed user |
| `django_admin_log` | W by `platform_admin.tenants` and `set_recipient_limit` | "Created.", "Renamed from A to B." and the recipient-limit change message |

## Authorization

- Writers inherit the authorization of the operation they belong to. `authorize_change` runs inside the transaction and locks the tenant. `require_platform_admin` is an in-memory active, staff and superuser check, usually called before the transaction opens (`connect_epias` and `disconnect_epias` repeat it on a locked user row). Audit code adds no check of its own.
- Worker writers (`prepare_calibration`, training, automation `record_automatic_skip` and automatic activation) run without an actor check; automatic promotion checks the automation flag under the plant lock.
- Console reading: the console gate (`admin-console-access`): an active staff superuser with MFA evidence and a proof by the authenticator within the last hour. `AuditEvent`, `PlantEvent` and both ledgers use the read-only record browser. `plants.events.CONSOLE_PLANT_EVENT_DETAILS` lists the detail keys the console can display per plant action. The customer upload filename stays private.
- Rows cannot be removed by cascade: every FK is `PROTECT`. Only `trash._purge_region` and `_purge_plant` delete events explicitly.

## Failure paths

| Condition | Result |
| --- | --- |
| Operation raises after the event insert | Whole transaction rolls back, no event |
| Idempotent repeat (same name, schedule, pending request, review decision, approval, settings value, import file, existing account, already trashed or restored, nothing to normalize, no cooldown) | Returns early, no new event |
| `validate_binding` repeated | A new event every call |
| Provider error during `validate_binding` | Attempt marked failed, binding health `error` when the error refuses the binding, `connection_validation_failed` event with the error code and status, error re-raised |
| Undeclared action or detail for `AuditEvent`, `PlantEvent` or a security line | `ValueError` before the insert; a security line is dropped and reported as `security_line_failed` (event, error type) on the application log while the request continues; an unknown action is also refused by the database |
| Client IP missing or invalid in a signal | `client_ip` is null, login continues |
| Security log level above INFO or stdout dropped | Events vanish, there is no database copy |
| A record's message cannot be formatted | One line `DATE TIME LEVEL LOGGER unformattable_record error_type=TYPE origin=PATH:LINE` instead of a traceback |

## Rules and invariants

- Events are not an independent log: they exist only when the effect committed. Operations that check a workspace role take the tenant lock, then region, then plant or provider account, before inserting them; platform operations on one record (review decisions, approval, bindings, provider accounts) lock that record directly.
- The automatic promotion decision reads the candidate's events. Three `promotion_failed` skips end its retries. An activation or another skip reason also settles the candidate.
- `reminder_schedule_updated` carries `schedule_revision`, `visible_recipients` (addresses the saved schedule places in To or Cc; 0 when hidden) and `visible_outside` (those of them that are no active member's verified primary address), all integers counted from the final state by `notifications.operations.record_schedule_update`. A member's verified replacement records this event once per changed plant, with the confirming account as actor. Platform administrators can read it in the console. Its details contain counts only. A departure is recorded through the member removal or account erasure event (flows `member-removal`, `account-erasure`).
- Console visibility is narrower than storage: only events of non-trashed regions and, on the Overview, of provider accounts are shown, so a region's `region_trashed` row appears only after restore. The ledgers and `LogEntry` rows are never shown outside the admin record browser; `PlantEvent` rows also appear in the plant page's Recent activity, without automatic calibration rows. Each action shows its enumeration label once.
- Who acted on a plant: the event's actor is the person (null for an automatic step); connection events add `origin` (`platform`, `workspace`, `support_visit`, `system`, from `accounts.authorization.ActedBy`) and a disconnect its `cause`. A `configuration_created` event lists `changed_fields`, the compared `PlantConfiguration` fields whose value differs from the previous configuration, in model field order (all of them for the first one, none for a rebound without change). The plant page's Recent activity shows the person's name; the role is read in the Records list through `origin`. Rows written before these keys existed are not rewritten and show no detail.
- Purge deletes a region's `AuditEvent` rows and a plant's `PlantEvent` rows with chunked raw deletes and writes no tombstone. Provider-account events survive.
- Account erasure (flow `account-erasure`) deletes no event, ledger or `LogEntry` row: they keep pointing at the anonymized account. `erase_account --execute` writes one `account_erased` line naming only `target_id` when the erasure commits; a dry run writes none.
- A security line carries `event`, `user_id`, `client_ip` and only the details its event declares (`subject`, a keyed hash of an address, `tenant_id`, `target_id`, `reason`, `view`, `method`, `authenticator_type`, `provider`, `scope`, `count`), never an address, name, token, code or password; the formatter prefixes time, level and logger name. The sink and the metric count a line only from the containers `api`, `worker`, `notifications`, `dispatcher` and `migrate` (`jsonPayload.container.name`, numbered or `run-<id>`) and only when it starts `DATE TIME,ms LEVEL pyracast.security `.
- Every record starts one line at column 0 and indents its further lines (a traceback included) by four spaces. Every physical line is at most 4096 bytes with its line break (cut between UTF-8 characters) and is written and flushed by its own write call; line handlers on one stream share one lock, so lines of concurrent writers alternate whole. A line that reports a change (`CHANGE_EVENTS`) written inside a transaction leaves with its commit, so a rolled-back transaction or savepoint writes none; refusals, failed attempts and throttles are written at once. A signed-in refusal line is written at most once a minute per actor, view and code. Receivers use `dispatch_uid`, so repeated connection does not duplicate lines.

## Tests

- `tests/test_security_signals.py` (vocabulary, line schema, one redacted line per signal, undeclared details, commit-bound lines, refusal throttle), `tests/test_security_inventory.py` (each required event written once by its flow, redacted), `tests/test_security_audit.py` (throttling event), `tests/test_social_refusal_audit.py`, `tests/test_account_security.py`, `tests/test_social_accounts.py`.
- Log lines: `tests/test_log_lines.py` (indented continuation lines, bounded write calls, shared streams, unformattable records), `tests/test_container_log_lines.py` (a security line counts once, from an application container; records sharing a pipe or longer than a Docker line start no other entry; the health report read from stdout), with `tests/test_log_filters.py` checking the Logging filter evaluator those tests use.
- `tests/test_audit_details.py` (declared details per action, rows written only by their trail writer), `AuditEvent` rows per action: `test_region_editing.py`, `test_domain.py`, `test_provider_identity.py`, `test_provider_recovery.py`, `test_account_rotation.py`, `test_historical_reference_import.py`, `test_capacity_normalization_boundaries.py`, `test_trash_operations.py` (including purge), `test_validation_audit.py`, `test_reminder_revision.py`.
- Console rendering and labels: `tests/test_language.py` (`test_admin_audit_activity_shows_each_action_label_translated_once`), `tests/test_admin_workspace.py` and `tests/test_admin_workspace_management.py` (`LogEntry`), `tests/test_review_transitions.py` (decision events).
- `PlantEvent` as data: `tests/test_calibration_automation.py`, `tests/test_epias_authorization.py`, `tests/test_metering.py`.
- Ledgers: `tests/test_workspace_member_removal.py`, `tests/test_workspace_ledger_constraints.py`, `tests/test_invitation_acceptance.py` and `tests/test_workspace_admin_invitations.py` (administrator acceptance).
- Gaps: no Playwright coverage of console activity; console tests insert some rows by hand.
