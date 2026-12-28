# From main to production

A landing on `main` reaches production through `.github/workflows/release.yml` and
`deploy/install-release.sh`. Landing itself:
[developer-quality-gate.md](developer-quality-gate.md#landing-a-pull-request).

- The run testing the landing tree (PR or queue when `main` moved) builds and scans images uncached, named
  by that git tree. Release checks them before cloud credentials exist and deploys by digest.
- `gateway`, `postgres` and `rabbitmq` are the images production runs: a release that installed leaves them
  for 14 days, named by the git tree of their folder, and CI takes them from the last 20 successful Release
  runs on `main` (`.github/scripts/support_image.cjs`). A changed folder, or none left, is built.
- Every landing starts Release (CI skips `main`). Each run waits for the prior one and takes the newest
  commit, batching overlapping landings while spare runs end green. A daily run picks up lost or failed
  landings.
- Release deploys only a commit whose tree a run passed: the merge queue run that landed it, the pull request
  run that one reused, or a CI dispatch on `main` at that commit. It never takes an artifact found by name: forks
  can leave those. Sonar's analysis of `main` asks for the same proof (`prove_landing`).
- Any other commit turns its Release red. **To release it, or once its images (kept a day) are gone, dispatch CI
  on `main`, then Release.**
- A deployed commit goes out again only by a dispatch. `admit` refuses to go back: it compares with the serving
  commit and those whose release failed, so unreadable GitHub deployments decide nothing.
- A run leaves a newer `main` with another `release.yml` to that landing's run.
- `deploy/release_authorization.py` reads CI jobs by display name: renaming a job it names breaks releases.
- `admit` is the installer's one gate under the release lock. While `/var/lib/pyracast/release-blocked`
  exists, an automatic release's first try exits 3 without changes (a claimed restore exits 2 first). Only an
  operator's dispatch or re-run installs over it, or a second try over what its first began.
- A unit ending without status, a lost stage or a lock timeout exits 75; the job retries once, which
  refuses if `/var/lib/pyracast/release-run` records a reset-helper withdrawal. Stop a release unit with
  `systemctl stop`, never SIGKILL: a migration outliving its killed client keeps its lock.
- An automatic release keeps the serving `postgres`, `rabbitmq` or `gateway` image while its folder under
  `deploy/` is unchanged; a dispatch or re-run installs its own. A release is light when these can
  run on (healthy, same Compose hash) and no migration, unit or runtime password changes: it replaces `api`
  and `web` while the gateway holds requests up to 8 s, and dumps only if no backup is under an hour
  old; a full one dumps, for recovery, after both.
- The gateway mounts its files from `/opt/pyracast/gateway-files/<content hash>`, never pruned: Compose
  compares mounted paths, not contents.
- Commits that each touch only unshipped paths (`ALLOWLIST` in `deploy/release_scope.py`) do not release; a
  dispatch does.
- On a normal upgrade of a serving release, preflight runs before maintenance on its directory and staged
  secrets (a first install opens maintenance first); a migration `Precondition` with a pending parent, or
  rows written after planning, can still fail during `migrate`.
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
