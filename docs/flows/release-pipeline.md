# From main to production

Deploying landed `main` commits to production by verified digest. Landing itself lives in
[developer-quality-gate.md](developer-quality-gate.md#landing-a-pull-request); operator
recovery lives in [DEPLOYMENT.md](../DEPLOYMENT.md#operations-and-recovery).

## Where

- `.github/workflows/release.yml`, `.github/scripts/support_image.cjs` — release trigger,
  batching and support-image reuse.
- `deploy/release_authorization.py`, `deploy/release_scope.py` (`ALLOWLIST`) — CI proof
  verification and unshipped-path skip rules.
- `deploy/install-release.sh`, `deploy/release_record.py` (`admit`), `deploy/release_unit.py`,
  `deploy/bootstrap.sql` — installer, admission gate, systemd unit and DB bootstrap.

## How it works

1. CI builds and scans images uncached named by git tree (reusing unchanged `gateway`,
   `postgres` and `rabbitmq` support images from recent Release runs via `support_image.cjs`).
   Every landing on `main` triggers Release (batching overlapping landings to newest `main`;
   unshipped-only commits in `ALLOWLIST` skip unless dispatched).
2. Before cloud credentials exist, `release_authorization.py` verifies CI passed that exact
   tree (queue run, reused PR run, or CI dispatch on `main` — never by artifact name, which
   forks can forge; `prove_landing` enforces the same for Sonar on `main`).
3. `deploy/release_record.py` (`admit`) gates installation under the release lock: `0`
   admitted, `1` run-record write failed, `2` refused (interrupted restore or downgrade), `3`
   held by `/var/lib/pyracast/release-blocked` (trigger/retry dependent), `4` overtaken by a
   newer/serving commit. Light releases (unchanged healthy support images, no migration/unit/
   runtime-password change) swap `api`/`web` while the gateway briefly holds traffic; full
   upgrades keep the read-only web container serving [public pages](edge-gateway-and-tls.md)
   through migration. Check dump and Docker disk space before closing. Stop writers, sync
   the dump, verify upload and [row counts](../DATABASE.md#roles-retention-and-recovery) on a
   parallel disposable restore before migrating. Live restores stay transactional. Publish
   market files before replacing web and reopen once both HTTP services are healthy.
4. Normal upgrades run preflight before maintenance. A failure before `migrate` (or before a
   light release becomes `current`) restarts the previous release only when no prior blocked
   marker or recovery record prevents it; a failure after `migrate` and before promotion
   stops all writers and keeps public pages open while the maintenance route is active
   ([DEPLOYMENT.md](../DEPLOYMENT.md#a-release-that-fails-during-maintenance)); a failure
   after `current` is promoted leaves the new release serving under the marker while
   `deploy/release_recovery.py` finishes promotion (operator-opened maintenance is never
   cleared automatically).

## Must hold

- **No silent rollbacks or stale artifacts:** `admit` refuses going backward against serving
  or failed commits. If images expired or a commit lacks proof, **dispatch CI on `main`, then
  Release**. Renaming a CI job checked by `release_authorization.py` breaks releases.
- **Retry and stop discipline:** transient unit/lock failures exit `75` and retry once (refused
  if `/var/lib/pyracast/release-run` records a reset withdrawal). Always stop release units
  with `systemctl stop`, never `SIGKILL` (a migration outliving a killed client keeps its lock).
- **Gateway mounts:** Traefik mounts `/opt/pyracast/gateway-files/<content hash>` (never
  pruned) so Compose compares paths, not contents.
- **Migration safety:** `migrate` holds a session advisory lock (refusing pooled connections),
  bounds lock waits, rejects unknown ledger migrations even in `--plan`, and forbids
  `COMMIT`/`ROLLBACK` in atomic `RunSQL`. Non-atomic migrations must be idempotent (pinned by
  test). Extensions live in idempotent `deploy/bootstrap.sql`; model regeneration rules live
  in [DATABASE.md](../DATABASE.md).
- **Public probe & recovery:** with `PYRACAST_PUBLIC_ORIGIN` set, a failed probe fails
  `deploy` without a marker. The recovery timer restarts `current` only when no DB change or
  broker-image switch occurred.
