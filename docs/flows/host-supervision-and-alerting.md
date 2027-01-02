# Host supervision and alerts

Production host watchdog, container/application log alerts, backups and database restore
holds. Operator commands live in [DEPLOYMENT.md](../DEPLOYMENT.md#operations-and-recovery).

## Where

- `deploy/watchdog.py`, `deploy/release_recovery.py`, `deploy/operations_events.py`,
  `deploy/host_contract.py` — watchdog healing, release recovery, event catalogue and contract.
- `infra/terraform/monitoring.tf` — Cloud Monitoring policies (`operations`,
  `delivery_unreadable`, `unhandled_errors`, `container_log_heartbeat`).
- `src/pyracast/log_lines.py`, `log_redact.py`, `log_context.py` — structured JSON logging
  and redaction.
- `src/pyracast/notifications/transmitting.py`, `src/pyracast/orchestration/restore_hold.py`
  — mail-sender restart guard and restore-hold state.

## How it works

1. `pyracast.service` starts containers and leaves health to `deploy/watchdog.py` (failed
   starts retry indefinitely unless the release-blocked marker stands). Watchdog steps run
   independently and end with a heartbeat whose absence alerts.
2. When the release lock is free, no release-blocked marker stands and `pyracast.service` is
   active, the watchdog starts stopped containers and restarts unhealthy app containers (capped
   per hour -> `cap_reached`; paused, Engine-restarting, `compose run` and running PostgreSQL
   stay untouched; RabbitMQ restarts only on failed `ping`; busy threads in `worker`, `background`, `links` and `notifications` need
   a confirmation check). It never heals on a delivery-health result.
3. Cloud Monitoring alerts on `deploy/operations_events.py` (including
   [fault mails](fault-mails.md) and `delivery_unreadable`), `unhandled_errors`
   (`ERROR`/`CRITICAL` from `django.request`, `dramatiq.*`, `gunicorn.error Worker`,
   `pyracast.accounts.audit` `security_line_failed` in legacy/JSON lines, or
   `pyracast.uncaught`), and
   `container_log_heartbeat` (missing `dispatcher` `INFO` `dispatch_phase_finished`).
4. `/health/live/` skips the database; `/health/ready/` runs one query.

## Must hold

- **Safe `notifications` restart (`transmitting.py`):** restart only when no sender holds a DB
  session transmit lock and no claimed mail lease is live. A sender stuck past
  `LASTING_DEFERRAL_SECONDS` reports `not_restarted` (`mail_transmitting`). Cut in-flight mail
  is never resent (marked uncertain and alarmed unless trashed).
- **Maintenance markers:** the watchdog never clears a marker and alerts when one lingers.
  Only `deploy/release_recovery.py` clears an interrupted release's marker (never an
  operator's, [host recovery states](../DEPLOYMENT.md#host-recovery-states)).
- **Event contract and privacy:** every host event exists in `operations_events.py`,
  `monitoring.tf` and [Alert events](../DEPLOYMENT.md#alert-events). Logs never carry
  customer names, emails or keys (`log_redact.py`).

## Backups

- Maintenance never resets [backup alarms](../DEPLOYMENT.md#alert-events). Hourly uploads retry
  one pending archive. Weekly rehearsals use the latest backup pointer. [Frozen releases](release-pipeline.md)
  use a separate timer and restore container without advancing that pointer.
- [Offsite](../DEPLOYMENT.md#offsite-rehearsal) streams the first hourly dump each UTC day.
  `deploy/offsite.py` keeps seven nights after readback (size and SHA-256).
  A snapshot overdue by the 36-hour limit alerts once. The next send checks for failed
  drills or 33 days without a pass.
- Restore holds mail and scheduled work unless the helper proves nothing served after the
  dump (`prepare` dump or a release dump before its new code served; stop the old host first).
  The hold ends all sessions and support visits, revokes all active `PortfolioFeedToken`s
  (external feeds must re-authorize), clears delivery-off/scheduled-stop flags on every plant
  and clears trial end dates (listed on Overview for a week). Only post-restore sign-up,
  verification, sign-in/reset codes and invitations publish during the hold.
- **Before lifting (`lift_restore_hold --dry-run`):** turn off any plant that wants no forecast
  email (during a hold, console stop takes effect immediately, not at midnight) and reconcile
  post-dump member, recipient and invitation changes. Lifting marks started archive forecast
  mail uncertain (other open archive rows may end skipped), skips slots at or before cutoff
  and extends trashed plants due within a week.
