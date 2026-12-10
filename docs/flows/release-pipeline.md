# From main to production

A landing on `main` reaches production through `.github/workflows/release.yml` and
`deploy/install-release.sh`. Landing itself:
[developer-quality-gate.md](developer-quality-gate.md#landing-a-pull-request).

- CI builds the images once; Release deploys exactly those archives by digest, after scanning them again and
  before any cloud credential exists ([dependency-and-code-scanning.md](dependency-and-code-scanning.md)).
- Release deploys only the current `main` commit whose CI passed `CI result` and still has its image artifact;
  a commit that `main` has moved past ends green before `deploy` and cancels itself once `deploy` has started,
  so it records no successful deployment.
- `deploy/release_authorization.py` reads CI jobs by display name: renaming a job it names breaks releases.
- A push of `main` skips its test suites only when the newest merge queue run of that exact commit passed every
  job and ended before `main` reached it, within 24 hours, and nothing `main` gained since its last successful
  push run touches a pipeline path (`PIPELINE_DIRECTORIES` and `PIPELINE_FILES` there), so a pipeline change
  runs `main` in full once. CI's first job, Release and Sonar main judge this one proof (`prove_landing`); a
  fact that cannot be read proves nothing.
- `admit` is the installer's one gate under the release lock. While `/var/lib/pyracast/release-blocked`
  exists, the first attempt of a Release that CI started exits 3 there and changes nothing (a claimed restore
  exits 2 first); only an operator's dispatch or re-run installs over a held maintenance, or an automatic
  Release's own second try over the maintenance its admitted first try began. A held Release does not run
  again when the host's recovery timer later ends the maintenance.
- A unit that ends without a status, a lost stage or a lock timeout gives 75; the job then runs the same
  release once more, which acts only while its run's claim (`/var/lib/pyracast/release-run`) stands: every
  reset-helper command withdraws it before its first change. Stop a release unit with `systemctl stop`,
  never SIGKILL: a migration that outlives its killed client keeps its lock, and the second try ends 1 at
  `migrate --plan`.
- A release under a marker that stood before it starts the existing PostgreSQL container before its checks,
  because a clean shutdown leaves it stopped.
- Each Release is named after the CI run, attempt and commit it judges (`run-name`); landing tools read the
  commit there; a `workflow_run` head can be newer.
- A change only to unshipped paths (`ALLOWLIST` in `deploy/release_scope.py`) does not release on its own. A
  dispatch of Release always releases; a dispatch of CI alone does not.
- Checks that refuse a release run before maintenance, leaving the live release untouched; each release has
  its own directory and staged secrets, so a failed one never changes what the live one reads.
- A failure before `migrate` restarts the previous release; a later one leaves the site stopped for an
  operator ([DEPLOYMENT.md](../DEPLOYMENT.md#a-release-that-fails-during-maintenance)); one after promotion
  keeps it serving and the marker in place: the host finishes units and service under the installer's
  marker. Rerunning the live release ends 0 once its units, service and readiness check out.
- When a release leaves its marker, the host's recovery timer restarts the release in `current` only while
  no session or upgrade checkpoint records a database change and no other broker image opened the broker
  data: once `migrate` may have run, nothing shows an older release can serve the schema, and RabbitMQ does
  not guarantee downgrades. It also finishes a promotion whose session names the release in `current`,
  under the installer's marker; after `reset` only an interruption before promotion is continued. Every
  release refuses first (exit 2) while an interrupted `restore` holds the maintenance,
  which would put it on a partly restored database.
- Lock, marker, no `migrate --fake` and forward-only major upgrades: DEPLOYMENT.md
  [Operations and recovery](../DEPLOYMENT.md#operations-and-recovery) and
  [Major-upgrade recovery](../DEPLOYMENT.md#major-upgrade-recovery).

## Migrations

- `migrate` holds a session advisory lock, so a second runner fails at once, and refuses pooled connections,
  which would lose that lock. Its bounded lock wait fails DDL instead of queueing it behind live traffic; no
  `deploy/one-off.sh` container holds a transaction then: the installer takes `/var/lib/pyracast/one-off.lock`
  from them for its whole run and refuses while any other `api` one-off runs, a rehearsal probe aside.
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
