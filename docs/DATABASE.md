# Database

Living rules for Pyracast's PostgreSQL 19 schema, queries, migrations and operations. Guidelines,
not dogma: overturn a rule with measured evidence (plan, timing, lock check or rehearsal), a
one-line update here, and an independent reviewer, never its author.

## How a change travels

- **Bundling:** ship the smallest complete schema change. Bundle unrelated offline DDL into one
  maintenance outside EPİAŞ bidding and filing windows ([MARKET.md](MARKET.md)).
- **Review:** every migration, index, query, role, retention or standard change must be read by an
  independent reviewer, never its author.
- **Required updates:** regenerate `src/pyracast/schema_catalog.json`
  (`scripts/write_schema_catalog.py`) and API types on model changes; register non-model
  constraints/triggers in `src/pyracast/schema_objects.py`, purged-row references in
  `src/pyracast/trash.py` and `src/pyracast/workspace_deletion.py`, and new tables in
  `tests/support/table_policies.py`.

## Keys, types, constraints and frozen rows

- **Keys and deletes:** use `bigint` identity keys (`BigAutoField`). Foreign keys are validated,
  `DEFERRABLE INITIALLY DEFERRED` and `ON DELETE NO ACTION` so budgeted purge
  (`src/pyracast/trash.py`) deletes children before parents. Cross-plant and cross-workspace
  invariants use composite foreign keys and triggers in `src/pyracast/schema_objects.py`.
- **Types and intervals:** store UTC `timestamptz` with IANA timezone, put units in column names,
  and keep unknowns `NULL`. Use `numeric` for energy/market amounts, `double precision` for
  weather, power and site/cell coordinates (`numeric(5,2)` for shared weather-point keys),
  `varchar`/`text` with `CHECK` (no `ENUM`), and `jsonb` checked by `pyracast.db.json_shape_check`.
  Read live rows through `active()` managers. Keep measurement (15/30/60 min), delivery (15/60),
  forecast (hourly) and market intervals independent.
- **Frozen rows:** acquisitions are immutable snapshots and corrections append revisions. Triggers
  freeze archived evidence, forecast issues, capacity and provenance while leaving `DELETE` open on
  plant-owned tables for purge.

## Indexes

- Add an index only with `EXPLAIN (ANALYZE, BUFFERS)` evidence on realistic volume; overlapping
  prefixes are allowed when plans or foreign keys use them.
- Build indexes on populated tables `CONCURRENTLY` in a separate `atomic = False` migration that
  repeats safely (checking definition and `indisvalid`, dropping any invalid index concurrently
  first).

## Queries and connections

- Query count must not grow with plant count: use set-based SQL and
  `select_related`/`prefetch_related`, never per-plant loops.
- Sessions connect directly (`CONN_MAX_AGE = 60`; `migrate` refuses pooled connections because
  migrations hold session advisory locks). Runtime timeouts live in `src/pyracast/settings.py`
  (lock 5 s, statement 60 s, idle in transaction 120 s). Bound work with
  `pyracast.db.read_snapshot`, `pyracast.db.limited_transaction`, `pyracast.db.limited_savepoint`
  and `pyracast.db.no_query_after`; never hold a transaction across HTTP or mail I/O.
- **Diagnostics:** `slow_statement` logs (`>= 1 s` without parameters, `backend`, plan from
  `5 s`), lock-wait logs, `pg_stat_statements` and database-level `track_io_timing = on`
  (`deploy/bootstrap.sql`).

## Migrations, locks and large tables

- Forward-only Django migrations own the schema (`0001_initial` per app, chain pinned in
  `src/pyracast/migration_history.py`); applied migrations never change. Refusing migrations open
  with `pyracast.db.Precondition` (checked by `migrate --plan` once parents apply). Direct SQL
  never creates business records.
- `migrate` (`src/pyracast/accounts/management/commands/migrate.py`) takes a session advisory
  lock, bounds waits (5 s lock, 900 s statement, 0 s idle), rejects unknown ledger rows and
  records atomic migrations before deferred SQL runs so earlier migrations survive a later failure
  and older code rejects newer ledger rows.
- **Classes:** An *additive* migration only creates tables referencing no existing table or adds
  plain-type nullable columns without default, check, unique constraint, index, foreign key or
  generation. Every other migration is *closing* — releases with due migrations currently run in
  maintenance ([release-pipeline.md](flows/release-pipeline.md)), and online rollouts would first
  require bounded lock retries, mixed-version purge checks and partial-commit rehearsal.
- **Large tables:** expand, backfill in resumable batches, switch callers, then contract. Add
  `CHECK`/`FOREIGN KEY` `NOT VALID`, then `VALIDATE CONSTRAINT` separately. Repair forward only
  ([DEPLOYMENT.md](DEPLOYMENT.md#operations-and-recovery)).

## Roles, retention and recovery

- `deploy/bootstrap.sql` maintains `postgres` (local-socket superuser), `pyracast_owner` (owns
  `public`, runs migrations, no database `CREATE`) and `pyracast_app` (table CRUD, read-only on
  `django_migrations` and `pg_stat_statements`, no DDL). Routine production reads run read-only
  under `pyracast_app` with bounded timeouts.
- Only the [links collector](flows/plant-links.md) uses `pyracast_links`. Bootstrap reapplies
  explicit collection grants after migrations and restores. New tables stay closed. The collector
  reads location and approval fields, cannot reassign grants and only receives IDs back from
  reply inserts. Test the migrated schema with `tests/test_deployment_bootstrap.py`.
  `deploy/runtime_secrets.py` derives its password from the pinned random app password with
  HMAC-SHA256 and stages a separate `links.env`. Both logins rotate together after drain.
  Keep `CREATE ROLE pyracast_links` on revert because later dumps name the role.
  The role limits database access only. The container still holds the broker login and site key.
- Every `public` table belongs to one policy in `tests/support/table_policies.py`, backed by
  scheduled sweeps in `src/pyracast/retention.py` (500 rows per cycle) and 30-day purge of trashed
  plants and workspaces (`src/pyracast/trash.py`, `src/pyracast/workspace_deletion.py`).
  Dumps keep the schemas but omit kept pasts (`UNLOGGED`), source replies (35-day sweep) and
  both session tables (`EXCLUDED_DATA` in `deploy/backup.py`). Users sign in again after restore.
  Only source counts project these exclusions to zero. Count every restored table, including
  sessions in older archives, and reject any difference from the archive's expected counts.
- Weekly rehearsals (`deploy/rehearsal.py`) sample live sizes outside backups and log live and
  restored top-ten sizes, dump bytes, dump seconds and recovery seconds in
  `pyracast_rehearsal_passed` (`deploy/operations_events.py`).
- **Recovery targets:** RPO <= 1 h; RTO <= 2 h ([DEPLOYMENT.md](DEPLOYMENT.md#restore-a-backup)).
