import fcntl
import hashlib
import importlib.util
import inspect
import json
import os
import re
import struct
import sys
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from typing import Any

import django
import psycopg
from django.apps import apps
from django.conf import settings as django_settings
from django.contrib.contenttypes.models import ContentType
from django.db import DEFAULT_DB_ALIAS, connections
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.backends.base.creation import TEST_DATABASE_PREFIX
from django.db.migrations.loader import MigrationLoader
from django.db.models.signals import post_migrate, pre_migrate
from psycopg import sql

SCHEMA_KEY_VERSION = "2"
MAX_CACHED_TEMPLATES = 4
# Distinct from MIGRATION_LOCK ("PYRA") so template locks never contend with migrations.
TEMPLATE_LOCK_NAMESPACE = 0x5059544D
STAGING_LOCK_NAMESPACE = 0x50595453
ROOT = Path(__file__).resolve().parents[2]
IGNORED_MIGRATION_SUFFIXES = frozenset({".pyc", ".pyo"})


@dataclass
class TemplateLease:
    """Holds a shared PostgreSQL advisory lock pinning a cached template until copied."""

    name: str
    _session: psycopg.Connection | None
    _lock_key: tuple[int, int]

    def release(self) -> None:
        session = self._session
        self._session = None
        if session is None:
            return
        try:
            if not session.closed:
                session.execute("SELECT pg_advisory_unlock_shared(%s, %s)", self._lock_key)
        finally:
            session.close()

    def __enter__(self) -> TemplateLease:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


def reuse_migrated_template(environ: Mapping[str, str] | None = None) -> bool:
    """Reuse a schema-keyed migrated template only outside CI environments."""
    env = os.environ if environ is None else environ
    return not (env.get("CI") or env.get("GITHUB_ACTIONS"))


def _write_marker_atomically(path: Path, content: str) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}")
    temporary.write_text(content, encoding="utf-8")
    os.replace(temporary, path)


def shared_database(
    run_directory: Path, label: str, build: Callable[[], str], *, keep: bool = False
) -> str:
    """Name the database `build` made for this run; the first worker to ask builds it."""
    built = run_directory / f"{label}.{'kept' if keep else 'database'}"
    with (run_directory / f"{label}.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not built.exists():
            _write_marker_atomically(built, build())
    return built.read_text(encoding="utf-8")


def reach_server_directly() -> None:
    """Leave out Docker's own process, which hands every query to a published port on.

    The server behind such a port names another address than the configured one.
    """
    with server_session() as session:
        identity = "SELECT pg_postmaster_start_time(), system_identifier FROM pg_control_system()"
        server = session.execute(identity).fetchone()
        own = session.execute("SELECT host(inet_server_addr()), inet_server_port()").fetchone()
    assert own is not None
    address, port = own
    if address is None:
        return
    direct = connections[DEFAULT_DB_ALIAS].get_connection_params() | {
        "host": address,
        "port": port,
        "connect_timeout": 2,
        "dbname": "postgres",
    }
    try:
        with psycopg.connect(**direct) as session:
            if session.execute(identity).fetchone() != server:
                return
    except psycopg.OperationalError:
        return
    for alias in connections:
        connections[alias].settings_dict.update(HOST=address, PORT=str(port))


def _open_server_session() -> psycopg.Connection:
    server = connections[DEFAULT_DB_ALIAS].get_connection_params() | {"dbname": "postgres"}
    session = psycopg.connect(**server, autocommit=True)
    try:
        session.execute("SET statement_timeout = '300s'")
        session.execute("SET lock_timeout = '300s'")
    except BaseException:
        session.close()
        raise
    return session


@contextmanager
def server_session() -> Iterator[psycopg.Connection]:
    """Connect beside the test databases, with time to copy or drop one on a busy server."""
    with _open_server_session() as session:
        yield session


def drop_database(name: str) -> None:
    with server_session() as session:
        session.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
        )


def drop_shared_databases(run_directory: Path) -> None:
    for built in run_directory.glob("*.database"):
        drop_database(built.read_text(encoding="utf-8"))


def template_database_prefix(own_name: str) -> str:
    # Hash the full database name so long names never collide under PG's 63-byte identifier limit.
    owner_hash = hashlib.sha256(own_name.encode("utf-8")).hexdigest()[:12]
    return f"{TEST_DATABASE_PREFIX}tpl_{owner_hash}_"


def template_database_name(own_name: str, key: str) -> str:
    return f"{template_database_prefix(own_name)}{key[:16]}"


def staging_database_name(
    final_name: str, *, pid: int | None = None, nonce: str | None = None
) -> str:
    chosen_pid = os.getpid() if pid is None else pid
    chosen_nonce = uuid.uuid4().hex[:6] if nonce is None else nonce
    return f"{final_name}_s_{chosen_pid}_{chosen_nonce}"


def is_managed_template_name(prefix: str, name: str) -> bool:
    return re.fullmatch(rf"{re.escape(prefix)}[0-9a-f]{{16}}", name) is not None


def is_managed_staging_name(prefix: str, name: str) -> bool:
    return (
        re.fullmatch(rf"{re.escape(prefix)}[0-9a-f]{{16}}_s_[0-9]+_[0-9a-f]{{6}}", name) is not None
    )


def _advisory_key(namespace: int, name: str) -> tuple[int, int]:
    digest = hashlib.sha256(name.encode("utf-8")).digest()
    (subkey,) = struct.unpack(">i", digest[:4])
    return namespace, subkey


def template_lock_key(name: str) -> tuple[int, int]:
    return _advisory_key(TEMPLATE_LOCK_NAMESPACE, name)


def staging_lock_key(name: str) -> tuple[int, int]:
    return _advisory_key(STAGING_LOCK_NAMESPACE, name)


def _update_record(hasher: hashlib._Hash, label: str, payload: object) -> None:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=repr).encode(
        "utf-8"
    )
    hasher.update(f"{label}:{len(encoded)}:".encode())
    hasher.update(encoded)
    hasher.update(b"\n")


def _update_file(hasher: hashlib._Hash, label: str, name: str, path: Path) -> None:
    data = path.read_bytes()
    hasher.update(f"{label}:{name}:{len(data)}:".encode())
    hasher.update(data)
    hasher.update(b"\n")


def _server_schema_fingerprint(
    session: psycopg.Connection, base_template: str
) -> dict[str, object]:
    server_row = session.execute(
        "SELECT current_setting('server_version_num'), current_user"
    ).fetchone()
    assert server_row is not None
    template_row = session.execute(
        "SELECT oid, encoding, datlocprovider, datcollate, datctype, datlocale, "
        "daticurules, datcollversion, datdba::regrole::text, dattablespace, "
        "datacl::text, datconnlimit "
        "FROM pg_database WHERE datname = %s",
        [base_template],
    ).fetchone()
    if template_row is None or int(template_row[11]) == -2:
        raise RuntimeError(f"Base template database {base_template!r} is missing or invalid.")
    template_oid = template_row[0]
    role_settings = session.execute(
        "SELECT setrole::regrole::text, setconfig "
        "FROM pg_db_role_setting WHERE setdatabase IN (0, %s) ORDER BY 1, 2",
        [template_oid],
    ).fetchall()
    return {
        "server_version_num": str(server_row[0]),
        "current_user": str(server_row[1]),
        "base_template": base_template,
        "template_attributes": [
            str(value) if value is not None else None for value in template_row
        ],
        "db_role_settings": [[str(role), list(cfg)] for role, cfg in role_settings],
    }


def _migration_modules_setting() -> object:
    configured: Any = django_settings.MIGRATION_MODULES
    if isinstance(configured, Mapping):
        return sorted(
            (str(app), None if mod is None else str(mod)) for app, mod in configured.items()
        )
    # pytest-django's --no-migrations replaces MIGRATION_MODULES with DisableMigrations (no .items).
    entries: list[list[object]] = []
    for config in sorted(apps.get_app_configs(), key=lambda item: item.label):
        present = config.label in configured
        entries.append([config.label, configured[config.label] if present else "__default__"])
    return [type(configured).__qualname__, entries]


def _settings_schema_fingerprint(
    connection: BaseDatabaseWrapper, base_template: str
) -> dict[str, object]:
    test_options = {
        key: value
        for key, value in sorted(connection.settings_dict.get("TEST", {}).items())
        if key not in {"NAME", "TEMPLATE", "MIRROR"}
    }
    raw_options = connection.settings_dict.get("OPTIONS", {})
    db_options = raw_options.get("options") if isinstance(raw_options, Mapping) else None
    return {
        "schema_key_version": SCHEMA_KEY_VERSION,
        "python_version": list(sys.version_info[:3]),
        "django_version": django.__version__,
        "installed_apps": list(django_settings.INSTALLED_APPS),
        "auth_user_model": django_settings.AUTH_USER_MODEL,
        "default_auto_field": django_settings.DEFAULT_AUTO_FIELD,
        "migration_modules": _migration_modules_setting(),
        "database_routers": [
            router if isinstance(router, str) else repr(router)
            for router in django_settings.DATABASE_ROUTERS
        ],
        "caches": django_settings.CACHES,
        "engine": connection.settings_dict["ENGINE"],
        "user": connection.settings_dict.get("USER", ""),
        "db_options": db_options,
        "base_template": base_template,
        "test_options": test_options,
    }


def _migration_package_files(module_name: str) -> tuple[str, list[tuple[str, Path]]]:
    try:
        spec = importlib.util.find_spec(module_name)
    except ModuleNotFoundError:
        return "missing", []
    if spec is None:
        return "missing", []
    if spec.submodule_search_locations:
        files: list[tuple[str, Path]] = []
        for location in sorted(spec.submodule_search_locations):
            base = Path(location)
            if not base.is_dir():
                continue
            for path in sorted(base.rglob("*")):
                if not path.is_file():
                    continue
                relative = path.relative_to(base)
                if "__pycache__" in relative.parts or path.suffix in IGNORED_MIGRATION_SUFFIXES:
                    continue
                files.append((relative.as_posix(), path))
        return "package", files
    if spec.origin and Path(spec.origin).is_file():
        origin = Path(spec.origin)
        return "module", [(origin.name, origin)]
    return "empty", []


def _model_schema_metadata() -> tuple[list[dict[str, object]], list[Path]]:
    metadata: list[dict[str, object]] = []
    model_files: set[Path] = set()
    for model in sorted(
        apps.get_models(include_auto_created=True, include_swapped=True),
        key=lambda item: (item._meta.app_label, item._meta.model_name or ""),
    ):
        opts = model._meta
        metadata.append(
            {
                "app_label": opts.app_label,
                "model_name": opts.model_name,
                "verbose_name": str(opts.verbose_name),
                "default_permissions": list(opts.default_permissions),
                "permissions": [[codename, str(name)] for codename, name in opts.permissions],
                "db_table": opts.db_table,
                "managed": opts.managed,
                "proxy": opts.proxy,
                "swapped": bool(opts.swapped),
            }
        )
        source = inspect.getsourcefile(model)
        if source:
            model_files.add(Path(source).resolve())
    return metadata, sorted(model_files)


def _signal_receivers_fingerprint() -> tuple[
    list[tuple[str, str, list[tuple[str, str]]]], list[Path]
]:
    # Preserve dispatch order and sender bindings; changing either can change post_migrate output.
    senders: list[tuple[str, Any]] = [
        ("None", None),
        *((cfg.label, cfg) for cfg in sorted(apps.get_app_configs(), key=lambda item: item.label)),
    ]
    records: list[tuple[str, str, list[tuple[str, str]]]] = []
    files: set[Path] = set()
    for signal_name, signal in (("pre_migrate", pre_migrate), ("post_migrate", post_migrate)):
        for sender_label, sender in senders:
            bound: list[tuple[str, str]] = []
            for receiver in chain(*signal._live_receivers(sender)):
                bound.append(
                    (
                        getattr(receiver, "__module__", ""),
                        getattr(receiver, "__qualname__", repr(receiver)),
                    )
                )
                try:
                    source = inspect.getsourcefile(receiver)
                except TypeError:
                    source = None
                if source:
                    files.add(Path(source).resolve())
            if bound:
                records.append((signal_name, sender_label, bound))
    return records, sorted(files)


def _explicit_schema_files(root: Path) -> list[Path]:
    package = root / "src" / "pyracast"
    candidates: list[Path] = [
        Path(__file__).resolve(),
        root / "uv.lock",
        package / "settings.py",
        package / "db.py",
        package / "schema_objects.py",
        package / "schema_catalog.py",
        package / "migration_history.py",
        package / "accounts" / "cache.py",
        package / "accounts" / "management" / "commands" / "migrate.py",
        *sorted(package.rglob("*models*.py")),
    ]
    settings_spec = importlib.util.find_spec(django_settings.SETTINGS_MODULE)
    if settings_spec is not None and settings_spec.origin:
        candidates.append(Path(settings_spec.origin).resolve())
    return sorted({path.resolve() for path in candidates if path.is_file()})


def migrated_schema_key(
    server_info: Mapping[str, object],
    *,
    connection: BaseDatabaseWrapper | None = None,
    root: Path = ROOT,
) -> str:
    """Hash every schema, migration, model, signal, settings and server input fail-closed."""
    active = connections[DEFAULT_DB_ALIAS] if connection is None else connection
    base_template = str(server_info["base_template"])
    hasher = hashlib.sha256()

    _update_record(hasher, "server", dict(server_info))
    _update_record(hasher, "settings", _settings_schema_fingerprint(active, base_template))

    for app_config in sorted(apps.get_app_configs(), key=lambda config: config.label):
        module_name, explicit = MigrationLoader.migrations_module(app_config.label)
        if module_name is None:
            _update_record(hasher, "migrations", [app_config.label, None, explicit])
            continue
        kind, files = _migration_package_files(module_name)
        _update_record(hasher, "migrations", [app_config.label, module_name, explicit, kind])
        for relative, path in files:
            _update_file(hasher, "migration_file", f"{app_config.label}:{relative}", path)

    model_metadata, model_files = _model_schema_metadata()
    _update_record(hasher, "models", model_metadata)

    receiver_records, receiver_files = _signal_receivers_fingerprint()
    _update_record(hasher, "signals", receiver_records)

    resolved_root = root.resolve()
    for path in sorted({*_explicit_schema_files(root), *model_files, *receiver_files}):
        if not path.is_file():
            continue
        label_path = (
            path.relative_to(resolved_root).as_posix()
            if path.is_relative_to(resolved_root)
            else path.as_posix()
        )
        _update_file(hasher, "input_file", label_path, path)

    return hasher.hexdigest()


def _close_default_and_mirrors() -> None:
    connections[DEFAULT_DB_ALIAS].close()
    for alias, config in connections.databases.items():
        if config.get("TEST", {}).get("MIRROR") == DEFAULT_DB_ALIAS:
            connections[alias].close()


def migrated_database(name: str | None = None) -> str:
    """Make a database that holds every migration and no test's rows."""
    connection = connections[DEFAULT_DB_ALIAS]
    database, test = connection.settings_dict, connection.settings_dict["TEST"]
    own_name, own_test_name = database["NAME"], test["NAME"]
    target = f"{TEST_DATABASE_PREFIX}{own_name}_migrated" if name is None else name
    test["NAME"] = target
    try:
        connection.creation.create_test_db(verbosity=0, autoclobber=True)
    finally:
        # PostgreSQL refuses to copy or rename a database that still has a session.
        _close_default_and_mirrors()
        database["NAME"], test["NAME"] = own_name, own_test_name
        # Migrating cached the new database's content types under the alias of the tests' own.
        ContentType.objects.clear_cache()
    return target


def _classify_database_row(row: tuple[Any, ...] | None) -> str | None:
    if row is None:
        return None
    conn_limit, owned = int(row[0]), bool(row[1])
    if not owned:
        return "foreign"
    return "invalid" if conn_limit == -2 else "valid"


def _database_state(session: psycopg.Connection, name: str) -> str | None:
    row = session.execute(
        "SELECT datconnlimit, datdba = (SELECT oid FROM pg_roles WHERE rolname = current_user) "
        "FROM pg_database WHERE datname = %s",
        [name],
    ).fetchone()
    return _classify_database_row(row)


def _try_drop_if_unlocked(
    session: psycopg.Connection, candidate: str, lock_key: tuple[int, int]
) -> None:
    locked = session.execute("SELECT pg_try_advisory_lock(%s, %s)", lock_key).fetchone()
    if not locked or not locked[0]:
        return
    try:
        session.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(candidate)))
    except psycopg.errors.ObjectInUse, psycopg.errors.InvalidCatalogName:
        return
    finally:
        if not session.closed:
            session.execute("SELECT pg_advisory_unlock(%s, %s)", lock_key)


def _prune_old_templates(
    session: psycopg.Connection, prefix: str, keep: str, *, max_cached: int
) -> None:
    rows = session.execute(
        "SELECT datname, datconnlimit FROM pg_database "
        "WHERE datdba = (SELECT oid FROM pg_roles WHERE rolname = current_user) "
        "AND starts_with(datname, %s) ORDER BY oid DESC",
        [prefix],
    ).fetchall()
    kept_templates = 0
    for raw_name, conn_limit in rows:
        name = str(raw_name)
        if name == keep:
            kept_templates += 1
            continue
        if is_managed_staging_name(prefix, name):
            _try_drop_if_unlocked(session, name, staging_lock_key(name))
            continue
        if not is_managed_template_name(prefix, name):
            continue
        if int(conn_limit) != -2 and kept_templates < max_cached:
            kept_templates += 1
            continue
        _try_drop_if_unlocked(session, name, template_lock_key(name))


def _downgrade_to_lease(
    session: psycopg.Connection, name: str, lock_key: tuple[int, int], prefix: str, max_cached: int
) -> TemplateLease:
    # Acquire shared lock before releasing exclusive lock so no pruner can slip in between.
    session.execute(
        "SELECT pg_advisory_lock_shared(%s, %s), pg_advisory_unlock(%s, %s)",
        [*lock_key, *lock_key],
    )
    _prune_old_templates(session, prefix, name, max_cached=max_cached)
    return TemplateLease(name=name, _session=session, _lock_key=lock_key)


def _current_key(
    session: psycopg.Connection, connection: BaseDatabaseWrapper, base_template: str
) -> str:
    return migrated_schema_key(
        _server_schema_fingerprint(session, base_template), connection=connection
    )


def _build_and_publish_template(
    session: psycopg.Connection,
    connection: BaseDatabaseWrapper,
    base_template: str,
    name: str,
    key: str,
    builder: Callable[[str], str],
) -> str | None:
    """Build into a locked staging DB and rename to `name`, or return a new key on drift."""
    staging = staging_database_name(name)
    s_lock = staging_lock_key(staging)
    session.execute("SELECT pg_advisory_lock(%s, %s)", s_lock)
    try:
        built = builder(staging)
        if built != staging:
            raise RuntimeError(f"Expected staging database {staging!r}, got {built!r}.")
        after_key = _current_key(session, connection, base_template)
        if after_key != key:
            session.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(staging))
            )
            return after_key
        session.execute(
            sql.SQL("ALTER DATABASE {} RENAME TO {}").format(
                sql.Identifier(staging), sql.Identifier(name)
            )
        )
        return None
    except BaseException:
        if not session.closed:
            session.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(staging))
            )
        raise
    finally:
        if not session.closed:
            session.execute("SELECT pg_advisory_unlock(%s, %s)", s_lock)


def acquire_cached_migrated_database(
    *,
    rebuild: bool = False,
    max_cached: int = MAX_CACHED_TEMPLATES,
    own_name: str | None = None,
    build: Callable[[str], str] | None = None,
) -> TemplateLease:
    """Build or reuse a schema-keyed migrated template and return a shared-lock lease on it."""
    connection = connections[DEFAULT_DB_ALIAS]
    owner = str(connection.settings_dict["NAME"]) if own_name is None else own_name
    base_template = str(connection.settings_dict["TEST"].get("TEMPLATE") or "template1")
    prefix = template_database_prefix(owner)
    builder: Callable[[str], str] = migrated_database if build is None else build
    session = _open_server_session()
    try:
        key = _current_key(session, connection, base_template)
        for _attempt in range(2):
            name = template_database_name(owner, key)
            lock_key = template_lock_key(name)
            session.execute("SELECT pg_advisory_lock(%s, %s)", lock_key)
            released = False
            try:
                verified_key = _current_key(session, connection, base_template)
                if verified_key != key:
                    key = verified_key
                    continue
                state = _database_state(session, name)
                if state == "foreign":
                    raise RuntimeError(f"Template database {name!r} is owned by another role.")
                if state == "invalid" or (rebuild and state == "valid"):
                    session.execute(
                        sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(name))
                    )
                    state = None
                if state == "valid":
                    lease = _downgrade_to_lease(session, name, lock_key, prefix, max_cached)
                    released = True
                    return lease
                drifted_key = _build_and_publish_template(
                    session, connection, base_template, name, key, builder
                )
                if drifted_key is not None:
                    key = drifted_key
                    continue
                lease = _downgrade_to_lease(session, name, lock_key, prefix, max_cached)
                released = True
                return lease
            finally:
                if not released and not session.closed:
                    session.execute("SELECT pg_advisory_unlock(%s, %s)", lock_key)
        raise RuntimeError("Schema inputs changed repeatedly while building the migrated template.")
    except BaseException:
        session.close()
        raise


def pin_cached_migrated_database(
    name: str,
    *,
    max_cached: int = MAX_CACHED_TEMPLATES,
    own_name: str | None = None,
    build: Callable[[str], str] | None = None,
) -> TemplateLease:
    """Acquire a shared lock on an existing template, falling back to rebuilding if pruned."""
    lock_key = template_lock_key(name)
    session = _open_server_session()
    try:
        session.execute("SELECT pg_advisory_lock_shared(%s, %s)", lock_key)
        if _database_state(session, name) == "valid":
            return TemplateLease(name=name, _session=session, _lock_key=lock_key)
    except BaseException:
        session.close()
        raise
    session.close()
    return acquire_cached_migrated_database(
        rebuild=False, max_cached=max_cached, own_name=own_name, build=build
    )
