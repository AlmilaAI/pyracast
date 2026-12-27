# Host supervision and alerts

A watchdog checks and repairs the production host; Cloud Monitoring turns host event lines into operator email
(`deploy/watchdog.py`, `infra/terraform/monitoring.tf`).

- `pyracast.service` starts the containers and leaves their health to the watchdog, so a slow one never fails
  the start. A failed start is tried again without end, up to five minutes apart, and does nothing while the
  release-blocked marker stands; from the fourth retry on it is reported.
- Watchdog steps are independent; each run ends with a heartbeat whose absence alerts. It heals only with the
  release lock free, no release-blocked marker and `pyracast.service` active
  ([DEPLOYMENT.md](../DEPLOYMENT.md#operations-and-recovery)), and never on a delivery-health result.
- It starts a stopped or missing container as it is and restarts an unhealthy application service; a paused
  container, or one the Engine is restarting, is reported and left alone. It ignores `compose run` containers.
  A `worker`, `background` or `notifications` container whose check finds a thread past its actor's
  bound is restarted only once that check fails again, right before its stop. It restarts
  RabbitMQ only when it does not answer `ping`, and never restarts a running PostgreSQL. After three heals
  of one service in an hour it reports `cap_reached` instead.
- `notifications` is restarted only while no sender is at work and no claimed mail may still begin
  (`src/pyracast/notifications/transmitting.py`). A sender holds a database session lock from its transmit
  marker until its outcome is stored, and PostgreSQL drops it when the sender dies, so a cancellation, reclaim
  or erasure of the row never hides a live sender. A claim counts while its lease runs on the wall clock. A
  sender at work for `LASTING_DEFERRAL_SECONDS`, longer than any
  mail actor may be busy, is reported `not_restarted` with reason `mail_transmitting` and left to a person. A
  consumer still partly alive can begin a mail after the guard's read; that mail is cut unless it ends within
  the 60 s stop grace and is never sent twice; unless its row was erased, it is stored as not known whether
  sent and alarmed unless its region is in the recycle bin.
- The watchdog never ends a maintenance and reports any marker older than 30 minutes. Of the timers only
  `deploy/release_recovery.py` ends one, that of an interrupted release with no recorded database or broker
  change or one promoted before it was interrupted, never an operator's
  ([DEPLOYMENT.md](../DEPLOYMENT.md#host-recovery-states)). A failed recovery try is a journal line until
  its three tries are spent, which alerts.
- A delivery failure is sent once it has lasted 20 minutes, longer than any heal or catch-up needs
  (`deploy/lasting_failures.py`). A release restarts that count; a second, which only a report without the
  failure or a reboot ends, sends it after 60 minutes. A new set is sent at once, the same set at most every
  four hours.
- `/health/live/` skips the database (container check); `/health/ready/` runs one query (releases, uptime).
- Each host event is declared once in `deploy/operations_events.py`, with its policy in
  `infra/terraform/monitoring.tf` or its reason to stay silent, and its row under
  [DEPLOYMENT.md](../DEPLOYMENT.md#alert-events); tests enforce all three. No line names a customer, an
  address or a key; test alerts never count toward a rate.

## Backups

- An hourly timer, and every release before the database changes, dump the database to a private bucket; a
  weekly rehearsal restores the newest dump into a throwaway PostgreSQL and proves it usable. No WAL
  archiving. The backup's age counts from the later of the last backup and the end of the last maintenance
  the watchdog saw, since hourly backups skip while a marker stands.
- Uploads never overwrite and the host may only create and read objects, so a compromised host cannot delete
  backups. Restoring: [DEPLOYMENT.md](../DEPLOYMENT.md#restore-a-backup).
- A restore holds mail and scheduled work unless its helper knows nothing served after the dump (a `prepare`
  dump, or a release's dump before its new code served). Stop the old host before restoring onto a
  replacement. The hold ends every session and support visit, records open archive reminders as possibly sent
  and settles the archive's claimed mail, so none holds off a `notifications` restart. No phase runs; only
  sign-in codes, reset codes and invitations asked for meanwhile go out.
- It turns on every plant whose [forecasts were off](forecast-email.md#settings), prints them, and Overview
  names them for a week with those whose [last mail day](company-offers.md) it closed. Turn off again whoever
  wants none; until the lift that counts at once.
- The restored database forgets changes since the dump to members, recipients and invitations, and sign-in
  works during the hold: at once revoke invitations that should be closed, remove who should not be
  a member or recipient, and invite who lacks an invitation.
  `lift_restore_hold --dry-run` lists what the lift ends. The lift records open archive mail and every slot
  at or before its cutoff as possibly sent; trashed plants due within a week are kept a week and warned again.
