# Database

Living rules for Pyracast's PostgreSQL 19 schema, queries, migrations and operations. These are
guidelines, not dogma: to overturn a rule, bring measured evidence (plan, timing, lock check or
rehearsal), update this page with the new rule and why in one line, and have an independent
reviewer from another strong model family read the change.

## How a change travels

- **Classification:** `pyracast.migration_history.classify_migration` sorts each migration from
  its operations and collected SQL into `additive` or `closing` (`tests/test_ledgered_migrations.py`);
  pull-request notes need no manual label.
- **Bundling:** ship schema changes with the smallest complete change. Bundle unrelated offline
  DDL into one planned maintenance outside EPİAŞ bidding and filing windows ([MARKET.md](MARKET.md)).
- **Review:** every migration, index, role, retention or standard change must be read by someone
  other than its author, always from another strong model family.
- **Required updates:** regenerate `src/pyracast/schema_catalog.json`
  (`scripts/write_schema_catalog.py`) and API types on model changes; register non-model
  constraints and triggers in `src/pyracast/schema_objects.py`, purged-row references in
  `src/pyracast/trash.py` and `src/pyracast/workspace_deletion.py`, and every new table in
  `TABLE_RETENTION` (`src/pyracast/retention.py`).

## Keys, types, constraints and frozen rows

- **Keys and deletes:** use `bigint` identity primary keys (`BigAutoField`). All foreign keys
  are validated, `DEFERRABLE INITIALLY DEFERRED` and `ON DELETE NO ACTION`
  (`tests/test_schema_catalog.py`); explicit budgeted purge (`src/pyracast/trash.py`) controls
  deletion instead of database cascades. Cross-plant and cross-workspace invariants use composite
  foreign keys and triggers in `src/pyracast/schema_objects.py`.
- **Types and intervals:** store UTC `timestamptz` with the location's IANA timezone, put units
  in column names, and keep unknowns `NULL`. Use `numeric` for meter/plan energy and market
  amounts, `double precision` for weather, coordinates and power, `varchar`/`text` with `CHECK`
  constraints (no PostgreSQL `ENUM`), and `jsonb` validated via `pyracast.db.json_shape_check`.
  Read live rows through `active()` managers so trashed locations hide descendants. Intervals stay
  independent: measurements (15/30/60 min), delivery (plant 15/60), forecast method (hourly) and
  market periods (contract).
- **Frozen rows:** acquisitions are immutable snapshots and corrections append revisions.
  `BEFORE UPDATE` and `BEFORE DELETE OR UPDATE` triggers in `src/pyracast/schema_objects.py`
  freeze archived evidence, forecast issues, capacity, meter/weather provenance and append-only
  tables while leaving `DELETE` open on plant-owned tables for `src/pyracast/trash.py`.

## Indexes

- Add an index only with `EXPLAIN (ANALYZE, BUFFERS)` evidence on realistic volume.
- Two indexes with an identical definition on one table fail CI (`tests/test_schema_catalog.py`).
  Overlapping leading-prefix indexes are allowed when query plans or foreign-key checks use them.
- Build indexes on populated tables `CONCURRENTLY` in a separate `atomic = False` migration
  listed in `NON_ATOMIC_MIGRATIONS` (`tests/test_ledgered_migrations.py`) and written to repeat
  safely (checking definition and `indisvalid`, dropping any invalid index concurrently first).

## Queries and connections

- Query count must not grow with the number of plants: use set-based SQL and
  `select_related`/`prefetch_related` rather than per-plant loops; keep customer pages independent
  of fleet size.
- Runtime sessions connect directly (`CONN_MAX_AGE = 60`; transaction pooling is refused because
  sessions hold advisory locks). Default runtime timeouts live in `src/pyracast/settings.py`
  (lock 5 s, statement 60 s, idle in transaction 120 s). Use `pyracast.db.read_snapshot`,
  `pyracast.db.limited_transaction`, `pyracast.db.limited_savepoint` and
  `pyracast.db.no_query_after` to bound work; never hold a transaction open across HTTP or mail
  I/O.
- **Diagnostics:** `slow_statement` logs (`>= 1 s` without parameter values, `backend`, plan from
  `5 s`), PostgreSQL `still waiting for` lock-wait logs, `pg_stat_statements` and database-level
  `track_io_timing = on` (`deploy/bootstrap.sql`). Server error, lock-wait and temp-file logs omit
  SQL text (`log_min_error_statement = panic`, `log_temp_files = 16MB`; constraint and deadlock
  details can still name values).

## Migrations, locks and large tables

- Forward-only Django migrations own the schema (`0001_initial` per app; chain pinned in
  `src/pyracast/migration_history.py`); applied migrations never change. Migrations refusing
  existing rows open with `pyracast.db.Precondition` (checked in `migrate --plan`). Direct SQL
  never creates business records.
- `migrate` (`src/pyracast/accounts/management/commands/migrate.py`) takes a session advisory
  lock, bounds waits (5 s lock, 900 s statement, 0 s idle), rejects unknown ledger rows and
  records atomic migrations before deferred SQL runs.
- **Classes (`classify_migration`):**
  - `additive`: atomic `CreateModel` (brief `SHARE ROW EXCLUSIVE` on referenced tables, no scan)
    and plain nullable `AddField` with no default, check, unique, index or foreign key (brief
    `ACCESS EXCLUSIVE`, metadata-only, no scan or rewrite).
  - `closing`: everything else — `NOT NULL`, defaults, `CHECK` or `FOREIGN KEY` on existing
    tables (`ACCESS EXCLUSIVE` or `SHARE ROW EXCLUSIVE` with scan), non-concurrent indexes
    (`SHARE`, blocks writes), column rewrites or stored generated columns (`ACCESS EXCLUSIVE`
    rewrite), drops, `RunSQL`, `RunPython`, `Precondition` or `atomic = False`. Every release with
    a due migration currently runs in maintenance ([release-pipeline.md](flows/release-pipeline.md)).
- **Large tables:** expand, backfill in resumable batches, switch callers, then contract. Add
  `CHECK` or `FOREIGN KEY` as `NOT VALID` and run `VALIDATE CONSTRAINT` separately
  (`SHARE UPDATE EXCLUSIVE`, allowing reads and writes). Repair forward only
  ([DEPLOYMENT.md](DEPLOYMENT.md#operations-and-recovery)).

## Roles and production reads

- `deploy/bootstrap.sql` (applied idempotently on every release and reset) maintains `postgres`
  (local-socket superuser for provisioning, backup and restore), `pyracast_owner` (owns `public`
  and runs migrations, no database `CREATE`) and `pyracast_app` (table CRUD, read-only on
  `django_migrations` and `pg_stat_statements`, no DDL).
- Routine production reads run read-only under `pyracast_app` with bounded statement timeouts;
  keep credentials and customer values out of logs and tracked files.

## Growth and retention

- Every table in `public` states its retention or why it stays in `TABLE_RETENTION`
  (`src/pyracast/retention.py`, enforced by `tests/test_schema_catalog.py`).
- Retention sweeps (`src/pyracast/retention.py`) run in bounded 500-row batches; trashed plants
  and workspaces purge children before parents after 30 days (`src/pyracast/trash.py`,
  `src/pyracast/workspace_deletion.py`). `method_forecasts_keptpast` (`UNLOGGED`) and
  `links_sourcereply` (35-day sweep) are excluded from backups.
- Weekly restore rehearsals (`deploy/rehearsal.py`) log the ten largest table sizes, dump size,
  dump seconds and recovery seconds in `pyracast_rehearsal_passed` (`deploy/operations_events.py`).

## Recovery targets

- **Targets:** data loss at most one hour (RPO <= 1 h); service back within two hours
  (RTO <= 2 h).
- Hourly and pre-release custom zstd dumps upload to private versioned storage (`deploy/backup.py`)
  and are rehearsed weekly on a throwaway PostgreSQL (`deploy/rehearsal.py`).
  `deploy/reset_database.py` re-applies `deploy/bootstrap.sql` on restore and verifies counts,
  roles, `track_io_timing`, migrations and restore holds ([DEPLOYMENT.md](DEPLOYMENT.md#restore-a-backup)).
