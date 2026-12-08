# Database service, role bootstrap and locked schema migrations

The release script (`deploy/install-release.sh`), a developer (`pyracast migrate`, the local launcher), CI and every pytest database build bring the PostgreSQL schema to the state the code expects. In production the script also converges the two application roles, their passwords and the `btree_gist` and `pg_stat_statements` extensions on every release. The overridden `migrate` command serializes runners with a session advisory lock, bounds lock, statement and idle-in-transaction waits and refuses a replaced migration history, so in a release a schema change either completes or leaves the application stopped.

## Entry points

- Command `pyracast migrate` / `python -m django migrate` / `call_command("migrate")` -> `pyracast.accounts.management.commands.migrate.Command`, which replaces Django's command because `pyracast.accounts` is an installed app. `handle` runs `refuse_replaced_history` and then `super().handle` inside `migration_session`. Adds `--lock-timeout-seconds` (default 5), `--statement-timeout-seconds` (default 900) and `--idle-in-transaction-timeout-seconds` (default 0, no bound); every stock flag (`--plan`, `--check`, `--fake`, `--database`) runs inside the same session.
- `deploy/install-release.sh` (root on the VM, started by `.github/workflows/release.yml` through `deploy/release_unit.py`): through compose service `migrate` it runs `check --deploy`, a connection wait, `migrate --plan` and `check_secrets` before maintenance, then `migrate` and `migrate --check` after maintenance starts. `deploy/bootstrap_database.py` has two steps: `converge` (before maintenance and again after `migrate`) feeds `deploy/bootstrap.sql` to `psql` and sets the owner's password; `switch-runtime` sets the runtime role's password once api and web have stopped. A first deployment (no `/opt/pyracast/current` symlink) starts `postgres` first, under the maintenance marker.
- `deploy/compose.yaml`: service `postgres` (image built from `deploy/postgres/Dockerfile`: `postgres:19.0-alpine3.24`, `gosu` removed, `libxml2`, `libssl3`, `libcrypto3`, `busybox`, `busybox-binsh` and `ssl_client` from the Alpine v3.24 repository, `pg_hba.conf`, user 70:70; read-only, `pg_isready` health check, `POSTGRES_DB: pyracast`, `--data-checksums`, `shared_preload_libraries=pg_stat_statements`, env file `database.env`) and one-shot service `migrate` (profile `release`, `restart: "no"`, command `pyracast migrate --noinput`, env files `runtime.env` then optional `migration.env`).
- `scripts/dev.py` `start`: runs `python -m django migrate --noinput` on every launcher start through `run_setup` (300 s subprocess timeout, output to `.dev/setup.log`). CI runs `migrate --noinput` and `migrate --check` (`.github/workflows/ci.yml`). `deploy/smoke.sh` converges the roles twice and migrates against a disposable PostgreSQL. Django's `create_test_db` calls the same command for each pytest database.

## Sequence

```mermaid
sequenceDiagram
    participant R as install-release.sh
    participant B as bootstrap_database.py
    participant PG as PostgreSQL
    participant M as migrate service
    R->>M: "pyracast check --deploy"
    opt first deploy (no current symlink), under release-blocked
        R->>PG: "compose up postgres, wait healthy"
    end
    R->>B: "converge release, staged secrets"
    B->>PG: "psql as postgres over the local socket: read verifiers"
    B->>PG: "bootstrap.sql plus ALTER ROLE owner password if it differs, one transaction"
    R->>M: "wait for database as owner, migrate --plan (takes the lock too), check_secrets"
    R->>R: "touch release-blocked, stop dispatcher and workers, notice gateway up, stop api web"
    R->>B: "switch-runtime: runtime role password from the staged secret"
    R->>PG: "backup.py prerelease, up postgres, wait, up rabbitmq"
    R->>M: "migrate --noinput as pyracast_owner"
    M->>PG: "check timeouts, pool, supported PG, autocommit, pg_try_advisory_lock"
    alt lock held by another runner
        M-->>R: "CommandError, exit 1"
    else lock acquired
        M->>PG: "set_config lock, statement and idle-in-transaction timeouts"
        M->>PG: "read django_migrations"
        alt ledger names a project migration not on disk
            M-->>R: "CommandError naming the rows and the reset, exit 1"
        else ledger matches the files
            M->>PG: "super().handle: migrations and django_migrations, each query on the locked connection"
        end
        M->>PG: "restore timeouts, pg_advisory_unlock"
    end
    R->>M: "migrate --check"
    R->>B: "converge again: the ledger table exists, its privileges are set"
    alt any step failed
        R-->>R: "trap: release-blocked stays, application stopped, before migrate an upgrade starts the previous release again"
    else success
        R->>R: "rm migration.env, up all, readiness, promote current, clear block"
    end
```

## Data

| Table | R/W | What |
| --- | --- | --- |
| `django_migrations` | R/W | Applied-migration ledger; read first by the replaced-history check, then for `--plan` and `--check`, written per applied migration, only by the owner |
| every application table | R/W (DDL) | Schema owned by migrations: one `0001_initial` per app (plus `connections` `0002_initial`, which breaks the `regions`/`connections` cycle) and a forward chain per app; a few forward migrations repair or copy rows (for example `metering` 0005 copies one revision per stored `epias_connected` event and prints written and skipped counts; `connections` 0005 fingerprints the stored provider API keys, stops before any change without `PYRACAST_SECRET_KEY` and prints the accounts left without a fingerprint). Objects models cannot declare come from `src/pyracast/schema_objects.py`: `RunSQL` for the composite foreign keys and the row triggers with their functions, `CreateExtension` for `btree_gist` in `accounts` 0001. `src/pyracast/migration_history.py` `HISTORY` lists the applied project migrations in chain order; `src/pyracast/schema_catalog.json` records the catalog of the schema they build |
| `pg_authid`, `pg_database`, `pg_namespace`, `pg_default_acl`, `pg_extension` | W (bootstrap) | Roles `pyracast_owner`, `pyracast_app` and their SCRAM verifiers; database ACL; `public` owner and default privileges; `btree_gist`; `pg_stat_statements` with its view and functions withheld from `PUBLIC`; the runtime role's write privileges on `django_migrations` revoked |
| Advisory lock `(0x50595241, 0x4D494752)` | W | Database-scoped session lock; its two-key space is distinct from the other advisory locks |

Forecasts migration `0010_remove_collection_schedule` drops the table that stored plant update times. Existing forecast jobs and audit events remain.

Three migrations run in order to store approval independently of provider sites. Regions migration `0012_independent_approval` copies each approved binding's location revision and first forecast job slot, including for suspended and trashed locations. It refuses a bound region without a forecast job and reports the region. Plants migration `0016_configuration_location` copies each configuration's historical location and revision from its binding. Notifications migration `0016_delivery_region_revision` keeps each delivery's location revision and removes its binding. It refuses a delivery whose schedule and binding belong to different regions and reports the delivery and regions.

## Authorization

- Role separation is the only authorization: `pyracast_owner` owns schema `public` and is the sole DDL identity and the only writer of the ledger; `pyracast_app` has `CONNECT`, schema `USAGE` and default DML and sequence privileges on objects the owner creates (`deploy/bootstrap.sql`). Both are `NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION`; `PUBLIC` loses database and schema access, and neither role has database `CREATE`.
- Credentials: the release's staged `runtime.env` supplies `pyracast_app`. The migration secret (only `PGUSER` and `PGPASSWORD`, enforced by `migration_files` in `deploy/runtime_secrets.py`) is staged as `migration.env`, which service `migrate` loads after `runtime.env` so the owner identity wins. `install-release.sh` deletes it after the second `converge` and, with the input JSON, in its exit trap. `bootstrap_database.py` takes those role names from `deploy/host_contract.py`, requires exactly them in the files, decides which roles' stored verifiers are stale before it renders any statement, prints only those role names, and reaches the `postgres` superuser through `docker compose exec` over the container socket; `deploy/postgres/pg_hba.conf` trusts the superuser only on the local socket and requires SCRAM over TCP for the two roles.
- The command has no permission check: whoever holds the connection settings can run it, including `--fake`. Releases, backups, the watchdog and the reset tool exclude each other through `/var/lib/pyracast/release.lock` (`flock`, 300 s in the installer).

## Failure paths

| Condition | Result |
| --- | --- |
| Timeout outside 1..2147483 s (idle bound 0..2147483), `OPTIONS["pool"]` set (even `{}`), not PostgreSQL or below 18, caller inside a transaction | `CommandError` before any lock is taken |
| Advisory lock already held (also for `--plan` and `--check`) | `CommandError` "Another Pyracast migration is running", exit 1, the same code `--check` uses for unapplied migrations |
| Physical connection replaced mid-run | Next query or the exit check raises `CommandError` "... session lock was lost"; the new connection is closed |
| Lock wait over 5 s or statement over 900 s | PostgreSQL error from Django; that migration's transaction rolls back, non-atomic migrations keep earlier steps |
| Restore or unlock SQL fails, or the connection is unusable | Connection is closed, which releases the lock; any error propagates |
| Bootstrap role-name mismatch, missing env file or `psql` error | `SystemExit` "Database provisioning failed; inspect database state and secret configuration." and no stderr; one transaction, so nothing is half applied |
| Ledger names a `pyracast.*` migration that is not on disk, in any mode | `CommandError` naming the rows and `deploy/reset_database.py`, before any signal, ledger write or DDL; in a release the `--plan` step fails before maintenance |
| Step before maintenance fails (`check --deploy`, metadata probe, `converge`, connection wait, `--plan`, `check_secrets`) on an existing release | Running release and its staged secrets untouched; the new release directory stays until pruned. On a first deploy the marker exists from the PostgreSQL start onward (`converge` to `check_secrets`), so those failures take the maintenance path |
| An automatic release finds `release-blocked` under the release lock | Held with exit 3 before any step; the marker, the maintenance session and the running containers stay as they are. Only an operator's dispatch or re-run installs over it |
| A step after maintenance began fails (drain, role switch, backup, `migrate`, `migrate --check`, readiness) | Trap stops the application (the gateway shows the maintenance notice unless the previous release's recovery helper refuses to run beside it) and keeps `release-blocked`, so `pyracast.service` does not start; `current` is not promoted. A failure before `migrate` of an upgrade that began without the marker starts the previous release again. SIGKILL skips the trap but the marker already exists |

## Rules and invariants

- The lock is a session lock on one physical connection because atomic and non-atomic migrations commit in between. Django pooling is rejected; release runs connect directly to service `postgres`. The 5 s lock timeout fails DDL that would queue behind live traffic; releases stop api, dispatcher and workers first, the local launcher keeps already running roles. The previous session values (runtime sessions carry 5 s lock, 60 s statement and 120 s idle-in-transaction timeouts from `DATABASES` options, and `CONN_HEALTH_CHECKS`) are restored afterwards.
- `bootstrap.sql` converges: every statement is idempotent, so the script applies it on every release (and the reset helper and the restore rehearsal apply it too). Verifiers are computed client-side (SCRAM-SHA-256, SASLprep like PostgreSQL) and a role's password is set only when its stored verifier does not verify; the `psql` session disables statement logging so no verifier reaches the server log. The owner's password converges in preflight because the serving release does not use it; the runtime role's changes only in `switch-runtime`, after api and web stopped. First-deploy order: block marker, postgres up, converge, connection wait, `--plan`, `check_secrets`, role switch, backup, migrate; the backup follows role creation.
- `btree_gist` must exist before `accounts` migration 0001 (its `CreateExtension`, ahead of the GiST exclusion constraints of `plants` and `incidents`) because the owner has no database `CREATE`; Django then skips the statement.
- `pyracast.schema_catalog.read_catalog` reads the schema in one statement, as any role, one entry per read; a read that did not run has no entry and compares as not read. It records tables with their sorted storage options (their TOAST table's too) and tablespace, columns with their position, type, declared array dimensions, default, statistics target and schema-qualified collation, every constraint (the NOT NULL constraints included), the enabled state of each internal constraint trigger named by constraint, table, event and function, indexes with their sorted storage options and tablespace, sequences with their owning column, triggers with their state, functions with their definition, extensions with their version (not `pg_stat_statements`, which `bootstrap.sql` provisions) and the comments on these objects, the schema and the recorded extensions, each keyed by PostgreSQL's machine-readable identity (an internal constraint trigger's by the same identity as its state). What an extension owns, directly or through an object it owns internally (the rewrite rules of `pg_stat_statements`' views), owners and privileges are left out; a rule added to an extension's view is reported. An object of a kind the application never creates (a view, a type, another schema, a policy, a rule, extended statistics, a cast, a large object and the others the module lists, each kind its own read) is a difference, and so is a relation, type, function, statistics object, operator, operator class or family, collation, conversion or text search object created in another schema; a constraint, rule, policy or trigger added to an existing relation of another schema is not read. `python -m scripts.write_schema_catalog` writes the snapshot from the configured database, which `migrate` built, creates or drops nothing and replaces the file only after the new contents are completely written; a schema change rewrites the snapshot in the same change.
- Restores observed on 2026-11-27 (production's 18.7 schema dump and a dump of a migrated database, both restored with 18.6 tools) stored 60 CHECK constraints and 6 partial-index predicates in another parsed form (an `IN` list came back as per-element casts), so their catalogs differed from a migrated one although both dumped the same text. Compare a restored database only with another restored one.
- The replaced-history check is permanent: Django ignores ledger rows without a file, so a database built from replaced migration files, or restored from an archive taken before the reset, would pass as migrated. Rows of other apps (Django, allauth) are not checked.

## Tests

- `tests/test_migration_command.py` (real PostgreSQL): the initial migration per app, every file on disk once in `HISTORY`, each depending on the one before it and each app ending at its last entry, the replaced-history refusal in every mode, rows of other apps ignored, idempotent run including `--plan` and `--check`, lock held across commits with timeouts restored, contention, failed body, SQL failure and cleanup, bounded lock wait, invalid timeouts, outer transaction, unsupported server (stub object), lost and replaced connection, pooling rejection, the idle-in-transaction bound. Every pytest database is also built through this command. `tests/test_schema_catalog.py` compares the built catalog with `src/pyracast/schema_objects.py` (composite foreign keys, triggers with their function source, extensions) and requires every foreign key to be validated and initially deferred. `tests/test_schema_snapshot.py`: the migrated test database serializes byte for byte to `src/pyracast/schema_catalog.json`; one rolled-back case per kind of change (default, type, array dimensions, statistics target, collation schema, moved column, NOT NULL, renamed or redefined constraint, deferrability, the insert and the delete check of one foreign key disabled, index, storage options of a table, its TOAST table and an index, options in another order comparing equal, a table or an index in another tablespace, sequence, trigger, function body, table, row security, extension, comments on a column, an internal key trigger, the schema and an extension) shows the comparison names exactly that object; each kind the catalog reports as never created is made through real DDL and named (a partitioned index, a window function and a base type with its input and output functions included), as are a large object, a table in `information_schema` and a rule on a view of `pg_stat_statements`; installing `pg_stat_statements` as `bootstrap.sql` does, and then commenting it, leaves the catalog equal; every read left out of the statement is named as not read and a read the snapshot lacks as not expected; the writer records the database it is connected to and an interrupted write leaves the previous file. `tests/test_deployment_bootstrap.py` (real PostgreSQL for the SQL; a stubbed `psql` for the steps; stale roles decided from the constant role list, `converge` printing only the changed role names, the role files and the stored-verifier query naming exactly the roles of `deploy/host_contract.py`): idempotent convergence, ledger writes refused to the runtime role, SCRAM verifiers equal to PostgreSQL's, passwords changed only when they differ and never logged, `switch-runtime`, role-name refusal. `tests/test_deployment_helpers.py` (syntax of the host helpers, `--help` without dependencies), `tests/test_deployment_secrets.py` (migration and database key sets).
- `deploy/test-release.sh` (CI, mocked docker, curl, python3, systemctl and flock) pins drain, role switch, backup and `migrate` ordering including both `converge` calls, `migrate --check`, the first-deploy branch, SIGKILL safety and `migration.env` cleanup; modes `plan` and `check-secrets` pin that a refused `migrate --plan` or `check_secrets` ends the release before the marker, any stop and the backup. `deploy/smoke.sh` (CI) runs the real `converge` twice, `switch-runtime` and a password rotation, `migrate` as owner, and checks the owner has no database `CREATE`, the runtime role cannot create tables or write the ledger, and no verifier reaches the database log.
- Gaps: default timeouts 5 and 900 and `--plan`/`--check` under contention are unasserted; the launcher's migrate step is mocked (`tests/test_dev_launcher.py`); no Playwright (no UI).
