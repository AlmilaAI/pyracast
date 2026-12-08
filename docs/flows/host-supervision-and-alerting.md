# Host supervision and alerts

A watchdog checks and repairs the production host; Cloud Monitoring turns host event lines into operator email
(`deploy/watchdog.py`, `infra/terraform/monitoring.tf`).

- Watchdog steps are independent; each run ends with a heartbeat whose absence alerts. It recovers only with
  the release lock free, no release-blocked marker and `pyracast.service` active
  ([DEPLOYMENT.md](../DEPLOYMENT.md#operations-and-recovery)), and restarts only failed application services,
  never a stopped or unhealthy PostgreSQL or RabbitMQ.
- `/health/live/` skips the database (container check); `/health/ready/` runs one query (releases, uptime).
- Each host event is declared once in `deploy/operations_events.py`, with its policy in
  `infra/terraform/monitoring.tf` and its row under [DEPLOYMENT.md](../DEPLOYMENT.md#alert-events); tests
  enforce all three. No line names a customer, an address or a key; test alerts never count toward a rate.

## Backups

- An hourly timer, and every release before the database changes, dump the database to a private bucket; a
  weekly rehearsal restores the newest dump into a throwaway PostgreSQL and proves it usable. No WAL archiving.
- Objects are deleted seven days after creation, as the published legal text promises; change that text before
  this rule or the optional daily tier in `infra/terraform/variables.tf`.
- Uploads never overwrite and the host may only create and read objects, so a compromised host cannot delete
  backups. Restoring: [DEPLOYMENT.md](../DEPLOYMENT.md#restore-a-backup).
