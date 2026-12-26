# From main to production

A landing on `main` reaches production through `.github/workflows/release.yml` and
`deploy/install-release.sh`. Landing itself:
[developer-quality-gate.md](developer-quality-gate.md#landing-a-pull-request).

- The merge queue run makes and scans the images of the exact commit that becomes `main`, without any image
  cache. Release verifies those archives before any cloud credential exists and deploys them by digest
  ([dependency-and-code-scanning.md](dependency-and-code-scanning.md)).
- `gateway`, `postgres` and `rabbitmq` are the images production runs: a release that installed leaves them
  for 14 days as `support-image-<name>-<git tree of its folder>`, and CI takes them from the newest of the last
  20 successful Release runs on `main` that has them (`.github/scripts/support_image.cjs`). A changed folder, or
  none left, is built; the job log says which.
- Release deploys a commit of `main` that passed `CI result`, with its own images and migrations, also after
  `main` moved on. Production never goes back: a commit ends green when a deployed one, or a newer one waiting
  as `deploy` begins, contains it. A deployed commit goes out again only by a dispatch. `admit` compares again
  with the serving commit and those whose release failed, so unreadable GitHub deployments decide nothing;
  unreadable waiting releases stop the job.
- GitHub runs the newest `release.yml`, so a commit from before its change leaves its release to a newer one.
  So does a commit whose waiting `main` run a newer landing replaced.
- `deploy/release_authorization.py` reads CI jobs by display name: renaming a job it names breaks releases.
- A push of `main` skips what the newest merge queue run of that exact commit passed, if that run ended before
  `main` reached it, within 24 hours and at its first attempt, and still has its images, also after a change to
  the pipeline itself; otherwise it runs in full and releases its own images. CI, Release and Sonar main judge
  this one proof (`prove_landing`).
- `admit` is the installer's one gate under the release lock. While `/var/lib/pyracast/release-blocked`
  exists, CI's first Release try exits 3 without changes (a claimed restore exits 2 first). Only an operator's
  dispatch or re-run installs over it, or a second try over what its first began.
- A unit ending without status, a lost stage or a lock timeout exits 75; the job retries once, which
  refuses if `/var/lib/pyracast/release-run` records a reset-helper withdrawal. Stop a release unit with
  `systemctl stop`, never SIGKILL: a migration outliving its killed client keeps its lock.
- An automatic release keeps the serving `postgres`, `rabbitmq` or `gateway` image while its folder under
  `deploy/` is unchanged; a dispatch or re-run installs its own. A release is light when these containers can
  run on (healthy, same Compose hash) and no migration, unit or runtime password changes: it replaces `api`
  and `web` while the gateway holds requests up to 8 s. The log names the path and, if full, why.
- The gateway mounts its files from `/opt/pyracast/gateway-files/<content hash>`, never pruned: Compose
  compares mounted paths, not contents.
- Commits that each touch only unshipped paths (`ALLOWLIST` in `deploy/release_scope.py`) do not release; a
  dispatch of Release always does.
- Checks that refuse a release run before maintenance; its own directory and staged secrets keep a failed one
  from changing what the live one reads.
- A failure before `migrate`, or before a light release is current, restarts the previous release; a later
  one leaves the site stopped for an operator
  ([DEPLOYMENT.md](../DEPLOYMENT.md#a-release-that-fails-during-maintenance)); one after promotion keeps it
  serving under the marker until the host finishes it. Rerunning the live release only checks it.
- With `PYRACAST_PUBLIC_ORIGIN` set, a failed probe of the public origin fails `deploy` after the new release
  serves, without a marker, and records no successful deployment.
- Under a release's marker, the recovery timer restarts `current` only while no session records a database
  change and no other broker image may have opened its data: an older release may not fit the schema, and
  RabbitMQ does not guarantee downgrades. It also finishes a promotion whose session names `current`.
- Operator steps: [Operations and recovery](../DEPLOYMENT.md#operations-and-recovery).

## Migrations

- `migrate` holds a session advisory lock, so a second runner fails, and refuses pooled connections,
  which would lose that lock. Its bounded lock wait fails DDL instead of queueing it behind live traffic.
- An atomic migration commits with its ledger row, so an interruption leaves a migration boundary and the
  forward retry continues there. It must never end its own transaction (no `COMMIT` or `ROLLBACK` in
  `RunSQL`) and writes only through the migration's connection, or its ledger row is no longer part of its
  commit. A non-atomic migration must be written to repeat; a guard test names each one.
- `migrate` refuses unknown project migrations in the ledger, including during `--plan` before
  maintenance. See [DEPLOYMENT.md](../DEPLOYMENT.md#database-reset-and-restore) for recovery.
- Only the owner role runs DDL and writes the ledger. Neither role may create at database level, so an
  extension goes into `deploy/bootstrap.sql`, which runs on every release and must stay idempotent.
- What a model change regenerates: [ARCHITECTURE.md](../ARCHITECTURE.md#database).
