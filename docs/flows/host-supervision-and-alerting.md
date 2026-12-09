# Host supervision and alerts

A watchdog checks and repairs the production host; Cloud Monitoring turns host event lines into operator email
(`deploy/watchdog.py`, `infra/terraform/monitoring.tf`).

- Watchdog steps are independent; each run ends with a heartbeat whose absence alerts. It heals only with the
  release lock free, no release-blocked marker and `pyracast.service` active
  ([DEPLOYMENT.md](../DEPLOYMENT.md#operations-and-recovery)), and never on a delivery-health result.
- It starts a stopped or missing container as it is and restarts an unhealthy application service; a paused
  container, or one the Engine is restarting, is reported and left alone. A `worker` or `notifications`
  container whose check finds a thread past its actor's bound is restarted only once that check fails again,
  right before its own stop, and `notifications` only once no mail lease ended less than `MAIL_EXCHANGE` ago.
  Every mail transport ends its exchange within `MAIL_TRANSPORT_EXCHANGE` of the transmit marker, and reports
  the mail not sent while its content has not gone out, so the outcome is stored inside that window. A
  restart begins only while the run has time to wait for its stop. It restarts RabbitMQ only when it does not answer
  `ping`, and never restarts a running PostgreSQL. After three heals of one service within an hour it reports
  `cap_reached` instead.
- The watchdog never ends a maintenance and reports any marker older than an hour. Of the timers only
  `deploy/release_recovery.py` ends one, that of an interrupted release with no recorded database or broker
  change or one promoted before it was interrupted, never an operator's
  ([DEPLOYMENT.md](../DEPLOYMENT.md#host-recovery-states)).
- `/health/live/` skips the database (container check); `/health/ready/` runs one query (releases, uptime).
- Each host event is declared once in `deploy/operations_events.py`, with its policy in
  `infra/terraform/monitoring.tf` or its reason to stay silent, and its row under
  [DEPLOYMENT.md](../DEPLOYMENT.md#alert-events); tests enforce all three. No line names a customer, an
  address or a key; test alerts never count toward a rate.

## Backups

- An hourly timer, and every release before the database changes, dump the database to a private bucket; a
  weekly rehearsal restores the newest dump into a throwaway PostgreSQL and proves it usable. No WAL
  archiving.
- Uploads never overwrite and the host may only create and read objects, so a compromised host cannot delete
  backups. Restoring: [DEPLOYMENT.md](../DEPLOYMENT.md#restore-a-backup).
