# From main to production

A landing on `main` reaches production through `.github/workflows/release.yml` and
`deploy/install-release.sh`. Landing itself:
[developer-quality-gate.md](developer-quality-gate.md#landing-a-pull-request).

- The merge queue run builds the images of the exact commit that becomes `main`, without a shared cache. Release
  deploys those archives by digest, after scanning them again and before any cloud credential exists
  ([dependency-and-code-scanning.md](dependency-and-code-scanning.md)).
- Release deploys a commit of `main` that passed `CI result`, with its own images and migrations, also after
  `main` moved on. Production never goes back: a commit ends green when a deployed one, or a newer one waiting
  as `deploy` begins, contains it. A deployed commit goes out again only by a dispatch. `admit` compares again
  with the serving commit and those whose release failed, so unreadable GitHub deployments decide nothing;
  unreadable waiting releases stop the job.
- GitHub runs the newest `release.yml`, so a commit from before a change to it leaves its release to a newer
  one. `deployment_record.cjs` records deployments: GitHub's own would name the newest commit of `main`.
- `deploy/release_authorization.py` reads CI jobs by display name: renaming a job it names breaks releases.
- A push of `main` skips what the newest merge queue run of that exact commit passed, if that run ended before
  `main` reached it, within 24 hours and at its first attempt, still has its images, and nothing `main` gained
  since its last successful push run touches a pipeline path (`PIPELINE_DIRECTORIES`, `PIPELINE_FILES`);
  otherwise it runs in full and releases its own images. CI, Release and Sonar main judge this one proof
  (`prove_landing`).
- `admit` is the installer's one gate under the release lock. While `/var/lib/pyracast/release-blocked`
  exists, CI's first Release try exits 3 without changes (a claimed restore exits 2 first). Only an operator's
  dispatch or re-run installs over it, or a second try over what its first began. A held Release does not
  re-run by itself.
- A unit ending without status, a lost stage or a lock timeout exits 75; the job retries once, which
  refuses if `/var/lib/pyracast/release-run` records a reset-helper withdrawal. Stop a release unit with
  `systemctl stop`, never SIGKILL: a migration outliving its killed client keeps its lock.
- A release under an earlier marker first starts the PostgreSQL container, which a clean shutdown stopped.
- A Release's `run-name` names the commit it judges; a `workflow_run` head can be newer.
- Commits since the deployed one that each touch only unshipped paths (`ALLOWLIST` in
  `deploy/release_scope.py`) do not release. A dispatch of Release always releases; a dispatch
  of CI alone does not.
- Checks that refuse a release run before maintenance. Each release has its own directory and staged
  secrets, so a failed one never changes what the live one reads.
- A failure before `migrate` restarts the previous release; a later one leaves the site stopped for an
  operator ([DEPLOYMENT.md](../DEPLOYMENT.md#a-release-that-fails-during-maintenance)); one after promotion
  keeps it serving and the marker in place: the host finishes units and service. Rerunning the live release
  checks them and its readiness.
- With `PYRACAST_PUBLIC_ORIGIN` set, Release then probes the public origin; a failed probe fails `deploy` after
  the new release serves, without a marker, and records no successful deployment.
- Under a release's marker, the recovery timer restarts `current` only while no session or upgrade checkpoint
  records a database change and broker evidence shows that no other image may have opened its data: an older
  release may not fit the schema, and RabbitMQ does not guarantee downgrades. It also finishes a promotion
  whose session names `current` under that marker; after `reset` only pre-promotion interruptions continue.
- Operator steps: [Operations and recovery](../DEPLOYMENT.md#operations-and-recovery) and
  [Major-upgrade recovery](../DEPLOYMENT.md#major-upgrade-recovery).

## Migrations

- `migrate` holds a session advisory lock, so a second runner fails, and refuses pooled connections,
  which would lose that lock. Its bounded lock wait fails DDL instead of queueing it behind live traffic; no
  one-off container holds a transaction then.
- An atomic migration commits with its ledger row, so an interruption leaves a migration boundary and the
  forward retry continues there. It must never end its own transaction (no `COMMIT` or `ROLLBACK` in
  `RunSQL`) and writes only through the migration's connection, or its ledger row is no longer part of its
  commit. A non-atomic migration must be written to repeat; a guard test names each one.
- `migrate` refuses a ledger naming a project migration no longer on disk, any database that holds more than
  a fresh build's seed rows while missing retired-data migrations (one partly built with targeted `migrate`
  must be recreated), and any backward plan that would unapply a retired-data migration; recover with
  [DEPLOYMENT.md](../DEPLOYMENT.md#database-reset-and-restore).
- Only the owner role runs DDL and writes the ledger. Neither role may create at database level, so an
  extension goes into `deploy/bootstrap.sql`, which runs on every release and must stay idempotent.
- What a model change regenerates: [ARCHITECTURE.md](../ARCHITECTURE.md#database).
