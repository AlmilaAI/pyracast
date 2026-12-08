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
- While `/var/lib/pyracast/release-blocked` exists, the first attempt of a Release that CI started exits 3
  under the release lock once `admit` passes (a claimed restore exits 2 first) and changes nothing; only an
  operator's dispatch or re-run installs over a held maintenance. A held Release does not run again when the
  host's recovery timer later ends the maintenance.
- Each Release is named after the CI run, attempt and commit it judges (`run-name`); the landing tools read the
  commit from that name, because a `workflow_run` run's own head can be a newer `main` commit.
- A change only to unshipped paths (`ALLOWLIST` in `deploy/release_scope.py`) does not release on its own. A
  dispatch of Release always releases; a dispatch of CI alone does not.
- Checks that refuse a release run before maintenance, leaving the live release untouched; each release has
  its own directory and staged secrets, so a failed one never changes what the live one reads.
- A failure before `migrate` restarts the previous release; a later one leaves the site stopped for an
  operator ([DEPLOYMENT.md](../DEPLOYMENT.md#a-release-that-fails-during-maintenance)); one after promotion
  keeps the new release serving and prints the command that finishes it.
- When a release leaves its marker, the host's recovery timer restarts the release in `current` only while
  no session or upgrade checkpoint records a database change and no other broker image opened the broker
  data: once `migrate` may have run, nothing shows an older release can serve the schema, and RabbitMQ does
  not guarantee downgrades. Every release, automatic or not, refuses first (exit 2) while an interrupted
  `restore` holds the maintenance, which would put it on a partly restored database.
- Lock, marker, no `migrate --fake` and forward-only major upgrades: DEPLOYMENT.md
  [Operations and recovery](../DEPLOYMENT.md#operations-and-recovery) and
  [Major-upgrade recovery](../DEPLOYMENT.md#major-upgrade-recovery).

## Migrations

- `migrate` holds a session advisory lock, so a second runner fails at once, and refuses pooled connections,
  which would lose that lock. Its bounded lock wait fails DDL instead of queueing it behind live traffic.
- It refuses a ledger that names a project migration no longer on disk, because Django would treat replaced
  history as migrated; recover with [DEPLOYMENT.md](../DEPLOYMENT.md#database-reset-and-restore).
- Only the owner role runs DDL and writes the ledger. Neither role may create at database level, so an
  extension goes into `deploy/bootstrap.sql`, which runs on every release and must stay idempotent.
- What a model change regenerates: [ARCHITECTURE.md](../ARCHITECTURE.md#database).
