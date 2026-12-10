# From main to production

A landing on `main` reaches production through `.github/workflows/release.yml` and
`deploy/install-release.sh`. Landing itself:
[developer-quality-gate.md](developer-quality-gate.md#landing-a-pull-request).

- CI builds images once; Release deploys those exact archives by digest after rescanning them before any cloud
  credential exists ([dependency-and-code-scanning.md](dependency-and-code-scanning.md)).
- Release deploys only current `main` when CI passed `CI result` and its image artifact remains; superseded
  commits end green before `deploy` and cancel themselves once `deploy` starts, recording no successful
  deployment.
- `deploy/release_authorization.py` reads CI jobs by display name: renaming a job it names breaks releases.
- A `main` push skips test suites only when that commit's newest merge-queue run passed every job and ended
  within 24 hours before `main` reached it, and nothing gained since the last successful push run touches
  `PIPELINE_DIRECTORIES` or `PIPELINE_FILES` there, so pipeline changes run `main` in full once. CI's first
  job, Release and Sonar main judge `prove_landing`; unreadable facts prove nothing.
- `admit` is the installer's one gate under the release lock. While `/var/lib/pyracast/release-blocked`
  exists, a CI-started Release's first attempt exits 3 unchanged (a claimed restore exits 2 first); only an
  operator dispatch or re-run installs over held maintenance, or an automatic Release's second try over
  maintenance its admitted first try began. Held Releases do not re-run when host recovery clears maintenance.
- A statusless unit, lost stage or lock timeout exits 75; the job retries once, refusing while
  `/var/lib/pyracast/release-run` records a reset-helper withdrew its claim before any change. Stop release
  units with `systemctl stop`, never SIGKILL: a migration outliving its killed client keeps its lock, failing
  the retry with 1 at `migrate --plan`.
- Under a pre-existing marker, a release starts the existing PostgreSQL container before checks because clean
  shutdown stops it.
- Each Release's `run-name` holds the CI run, attempt and commit; landing tools read the commit there since a
  `workflow_run` head can be newer.
- Changes only to unshipped paths (`ALLOWLIST` in `deploy/release_scope.py`) never release alone. Dispatching
  Release always releases; dispatching CI alone does not.
- Refusal checks run before maintenance, leaving the live release untouched; each release has its own
  directory and staged secrets, so a failed one never changes what the live one reads.
- Failure before `migrate` restarts the previous release; a later failure leaves the site stopped for an
  operator ([DEPLOYMENT.md](../DEPLOYMENT.md#a-release-that-fails-during-maintenance)); post-promotion failure
  keeps it serving with the marker in place while the host finishes units and service. Rerunning the live
  release exits 0 once units, service and readiness pass.
- After the installer clears maintenance, `deploy/probe_origin.py` probes the public anonymous session
  (required keys present, null `user` and `support`, unknown keys accepted) and sign-in page through the edge
  when `PYRACAST_PUBLIC_ORIGIN` is set; unset, it warns and exits 0. Unlike installer failures under
  maintenance, a probe failure leaves the new release serving with no maintenance marker, fails `deploy`,
  skips `cleanup` and leaves no successful deployment baseline for the next Release.
- Under a release's marker, the recovery timer restarts `current` only while no session or upgrade checkpoint
  records a database change and readable broker evidence shows `current`'s service container, no other-image
  container, and no record for this marker naming `current` (or no release) of another image possibly
  opening broker data: once `migrate` may have run, nothing shows an older release can serve the schema, and
  RabbitMQ does not guarantee downgrades. It also finishes a promotion whose session names `current` under
  that marker; after `reset` only pre-promotion interruptions continue. Every release exits 2 first while an
  interrupted `restore` holds maintenance, avoiding a partly restored database.
- Lock, marker, no `migrate --fake` and forward-only major upgrades: DEPLOYMENT.md
  [Operations and recovery](../DEPLOYMENT.md#operations-and-recovery) and
  [Major-upgrade recovery](../DEPLOYMENT.md#major-upgrade-recovery).

## Migrations

- `migrate` holds a session advisory lock, so a second runner fails at once, and refuses pooled connections,
  which would lose that lock. Its bounded lock wait fails DDL instead of queueing it behind live traffic; no
  `deploy/one-off.sh` container, nor an `api` one-off already running when the installer checks, holds a
  transaction then.
- An atomic migration commits with its ledger row, so an interruption leaves a migration boundary and the
  forward retry continues there. It must never end its own transaction (no `COMMIT` or `ROLLBACK` in
  `RunSQL`) and writes only through the migration's connection, or its ledger row is no longer part of its
  commit. A non-atomic migration must be written to repeat; a guard test names each one.
- `check_secrets` treats a secret table whose creating migrations are all unrecorded as not created yet.
- `migrate` refuses a ledger that names a project migration no longer on disk, because Django would treat
  replaced history as migrated; recover with [DEPLOYMENT.md](../DEPLOYMENT.md#database-reset-and-restore).
- Only the owner role runs DDL and writes the ledger. Neither role may create at database level, so an
  extension goes into `deploy/bootstrap.sql`, which runs on every release and must stay idempotent.
- What a model change regenerates: [ARCHITECTURE.md](../ARCHITECTURE.md#database).
