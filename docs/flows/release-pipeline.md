# From main to production

[Landing](developer-quality-gate.md#landing-a-pull-request) · [Operations](../DEPLOYMENT.md#operations-and-recovery)

## How it works

1. `.github/workflows/release.yml` batches landings on `main`. Unshipped-only changes
   (`deploy/release_scope.py` allowlist) require dispatch. CI builds and scans tree-tagged
   images, reusing unchanged gateway, PostgreSQL and broker images via
   `.github/scripts/support_image.cjs`.
2. Before cloud authentication, `deploy/release_authorization.py` checks exact-tree CI
   (queue, reused PR or dispatch). Artifact names can be forged. `prove_landing` checks Sonar.
3. Under the release lock, `deploy/release_record.py` admits (0), fails recording (1),
   refuses (2), holds (3), skips superseded runs (4) or defers to recovery (75).
   `deploy/install-release.sh` preflights before maintenance. Healthy unchanged support
   containers, units, schema and runtime passwords allow a light API/web swap behind held requests.
4. Check disk space before closing. Keep public pages open. Drain writers, migrate,
   publish market files and verify HTTP health before reopening.
5. With `deploy/frozen.py` already serving, unchanged PostgreSQL and broker images, spare
   capacity and fresh maintenance, sync the original OID and releases in
   `/var/lib/pyracast/frozen.json`. Rename the original to `pyracast_before` (socket only).
   Migrate a [FILE_COPY](https://www.postgresql.org/docs/19/sql-createdatabase.html)
   clone after reapplying database settings and grants. Keep API probes read-only behind
   maintenance. Before promoting `current`, recovery stops writers and atomically renames
   the original back. After promotion it finishes startup and never rewinds. Opening moves
   the record to `frozen-backup.json`. A forward fix can replace a broken worker release.
   Until verification, subsequent full releases use the archive path. Every ten minutes
   outside maintenance, `pyracast-frozen.timer` retries outstanding work without the release
   lock. Verify upload and [restored counts](../DATABASE.md#roles-retention-and-recovery)
   before dropping the original.
6. Otherwise sync, upload and verify the drained archive before migration (a held session
   retains its proven archive). Failures before migration or light promotion can resume
   unchanged data. Interrupted migrations stay [blocked](../DEPLOYMENT.md#a-release-that-fails-during-maintenance).
   Live restores remain transactional.

## Orphan recovery

After `unregistered_database`, use [maintenance](../DEPLOYMENT.md#a-release-that-fails-during-maintenance).
Quiesce releases and backups, hold the marker and stop writers. Verify a backup.
Record table counts, `SHOW data_directory` and `SELECT oid,datname FROM pg_database`.
After crash recovery, confirm the interrupted copy's numeric `base` directory has no matching
OID. Stop PostgreSQL cleanly. Move only that directory outside PGDATA on the same disk.
Restart, compare counts and check readiness before deleting the quarantine. If uncertain, stop.

## Must hold

- **Ancestry:** `admit` refuses going backward against serving
  or failed commits. If images expired or a commit lacks proof, **dispatch CI on `main`, then
  Release**. Renaming a CI job checked by `release_authorization.py` breaks releases.
- **Retries:** transient unit/lock failures exit `75` and retry once (refused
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
  `deploy` without a marker. Recovery respects operator markers and refuses broker downgrades.
