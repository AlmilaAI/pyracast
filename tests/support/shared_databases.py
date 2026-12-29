import ast
import fcntl
import hashlib
import importlib.util
import inspect
import json
import os
import struct
import sys
import weakref
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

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

SCHEMA_KEY_VERSION = "1"
MAX_CACHED_TEMPLATES = 4
# Distinct from MIGRATION_LOCK ("PYRA") so template builds never contend with migrations.
TEMPLATE_LOCK_NAMESPACE = 0x5059544D
MAX_OWNER_PREFIX_BYTES = 16
ROOT = Path(__file__).resolve().parents[2]
IGNORED_MIGRATION_SUFFIXES = frozenset({".pyc", ".pyo"})


def reuse_migrated_template(environ: Mapping[str, str] | None = None) -> bool:
    """Reuse a schema-keyed migrated template only outside CI environments."""
    env = os.environ if environ is None else environ
    return not (env.get("CI") or env.get("GITHUB_ACTIONS"))


def shared_database(
    run_directory: Path, label: str, build: Callable[[], str], *, keep: bool = False
) -> str:
    """Name the database `build` made for this run; the first worker to ask builds it."""
    built = run_directory / f"{label}.{'kept' if keep else 'database'}"
    with (run_directory / f"{label}.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not built.exists():
            built.write_text(build(), encoding="utf-8")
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


@contextmanager
def server_session() -> Iterator[psycopg.Connection]:
    """Connect beside the test databases, with time to copy or drop one on a busy server."""
    server = connections[DEFAULT_DB_ALIAS].get_connection_params() | {"dbname": "postgres"}
    with psycopg.connect(**server, autocommit=True) as session:
        session.execute("SET statement_timeout = '300s'")
        session.execute("SET lock_timeout = '300s'")
        yield session


def drop_database(name: str) -> None:
    with server_session() as session:
        session.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
        )


def drop_shared_databases(run_directory: Path) -> None:
    for built in run_directory.glob("*.database"):
        drop_database(built.read_text(encoding="utf-8"))


def _bounded_owner(own_name: str) -> str:
    encoded = own_name.encode("utf-8")
    if len(encoded) <= MAX_OWNER_PREFIX_BYTES:
        return own_name
    return encoded[:MAX_OWNER_PREFIX_BYTES].decode("utf-8", errors="ignore")


def template_database_prefix(own_name: str) -> str:
    return f"{TEST_DATABASE_PREFIX}{_bounded_owner(own_name)}_migrated_"


def template_database_name(own_name: str, key: str) -> str:
    return f"{template_database_prefix(own_name)}{key[:16]}"


def staging_database_name(final_name: str, *, pid: int | None = None) -> str:
    return f"{final_name}_tmp_{os.getpid() if pid is None else pid}"


def _update_record(hasher: hashlib._Hash, label: str, payload: object) -> None:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=repr).encode(
        "utf-8"
    )
    hasher.update(f"{label}:{len(encoded)}:".encode())
    hasher.update(encoded)
    hasher.update(b"\n")


def _update_file(hasher: hashlib._Hash, label: str, name: str, path: Path) -> None:
    data = path.read_bytes()
    header = f"{label}:{name}:{len(data)}:".encode()
    hasher.update(header)
    hasher.update(data)
    hasher.update(b"\n")


def _server_schema_fingerprint(
    session: psycopg.Connection, base_template: str
) -> dict[str, object]:
    version_row = session.execute("SELECT current_setting('server_version_num')").fetchone()
    assert version_row is not None
    template_row = session.execute(
        "SELECT encoding, datlocprovider, datcollate, datctype, daticulocale, daticurules "
        "FROM pg_database WHERE datname = %s",
        [base_template],
    ).fetchone()
    if template_row is None:
        raise RuntimeError(f"Base template database {base_template!r} does not exist.")
    return {
        "server_version_num": str(version_row[0]),
        "base_template": base_template,
        "template_attributes": list(template_row),
    }


def _settings_schema_fingerprint(
    connection: BaseDatabaseWrapper, base_template: str
) -> dict[str, object]:
    test_options = {
        key: value
        for key, value in sorted(connection.settings_dict.get("TEST", {}).items())
        if key not in {"NAME", "TEMPLATE", "MIRROR"}
    }
    migration_modules = sorted(
        (str(app), None if module is None else str(module))
        for app, module in django_settings.MIGRATION_MODULES.items()
    )
    database_routers = [
        router if isinstance(router, str) else repr(router)
        for router in django_settings.DATABASE_ROUTERS
    ]
    return {
        "schema_key_version": SCHEMA_KEY_VERSION,
        "python_version": list(sys.version_info[:3]),
        "django_version": django.__version__,
        "installed_apps": list(django_settings.INSTALLED_APPS),
        "auth_user_model": django_settings.AUTH_USER_MODEL,
        "default_auto_field": django_settings.DEFAULT_AUTO_FIELD,
        "migration_modules": migration_modules,
        "database_routers": database_routers,
        "caches": django_settings.CACHES,
        "engine": connection.settings_dict["ENGINE"],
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


def _resolve_project_module(module_name: str, src_root: Path) -> Path | None:
    if not module_name.startswith("pyracast"):
        return None
    base = src_root.joinpath(*module_name.split("."))
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.is_file():
            return candidate.resolve()
    return None


def _ast_imported_modules(path: Path, src_root: Path) -> list[str]:
    try:
        tree = ast.parse(path.read_bytes(), filename=str(path))
    except SyntaxError:
        return []
    relative = path.relative_to(src_root).with_suffix("")
    package = ".".join(relative.parts[:-1])
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            target = node.module or ""
            if node.level:
                try:
                    target = importlib.util.resolve_name("." * node.level + target, package)
                except ValueError:
                    continue
            if target:
                imported.append(target)
                imported.extend(f"{target}.{alias.name}" for alias in node.names)
    return imported


def _imported_project_modules(seed_files: Iterable[Path], src_root: Path) -> list[Path]:
    resolved_src = src_root.resolve()
    seen: set[Path] = set()
    queue: list[Path] = [path.resolve() for path in seed_files if path.is_file()]
    while queue:
        current = queue.pop()
        if current in seen or not current.is_relative_to(resolved_src):
            continue
        seen.add(current)
        if current.suffix != ".py":
            continue
        for module_name in _ast_imported_modules(current, resolved_src):
            resolved = _resolve_project_module(module_name, resolved_src)
            if resolved is not None and resolved not in seen:
                queue.append(resolved)
    return sorted(seen)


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


def _signal_receivers_fingerprint() -> tuple[list[tuple[str, str, str]], list[Path]]:
    names: list[tuple[str, str, str]] = []
    files: set[Path] = set()
    for signal_name, signal in (("pre_migrate", pre_migrate), ("post_migrate", post_migrate)):
        for entry in signal.receivers:
            receiver_ref = entry[1]
            receiver = (
                receiver_ref() if isinstance(receiver_ref, weakref.ReferenceType) else receiver_ref
            )
            if receiver is None:
                continue
            names.append(
                (
                    signal_name,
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
    return sorted(names), sorted(files)


def _static_schema_files(root: Path) -> list[Path]:
    candidates: list[Path] = [
        Path(__file__).resolve(),
        root / "uv.lock",
        root / "src" / "pyracast" / "settings.py",
        root / "src" / "pyracast" / "db.py",
        root / "src" / "pyracast" / "migration_history.py",
        root / "src" / "pyracast" / "accounts" / "management" / "commands" / "migrate.py",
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
    src_root = (root / "src").resolve()
    hasher = hashlib.sha256()

    _update_record(hasher, "server", dict(server_info))
    _update_record(hasher, "settings", _settings_schema_fingerprint(active, base_template))

    project_migration_seeds: list[Path] = []
    for app_config in sorted(apps.get_app_configs(), key=lambda config: config.label):
        module_name, explicit = MigrationLoader.migrations_module(app_config.label)
        if module_name is None:
            _update_record(hasher, "migrations", [app_config.label, None, explicit])
            continue
        kind, files = _migration_package_files(module_name)
        _update_record(hasher, "migrations", [app_config.label, module_name, explicit, kind])
        for relative, path in files:
            _update_file(hasher, "migration_file", f"{app_config.label}:{relative}", path)
            resolved = path.resolve()
            if resolved.is_relative_to(src_root) and resolved.suffix == ".py":
                project_migration_seeds.append(resolved)

    model_metadata, model_files = _model_schema_metadata()
    _update_record(hasher, "models", model_metadata)

    receiver_names, receiver_files = _signal_receivers_fingerprint()
    _update_record(hasher, "signals", receiver_names)

    static_files = _static_schema_files(root)
    project_closure = _imported_project_modules(
        [*project_migration_seeds, *model_files, *static_files], src_root
    )
    resolved_root = root.resolve()
    for path in sorted({*static_files, *model_files, *receiver_files, *project_closure}):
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


def _template_lock_key(name: str) -> tuple[int, int]:
    digest = hashlib.sha256(name.encode("utf-8")).digest()
    (subkey,) = struct.unpack(">i", digest[:4])
    return TEMPLATE_LOCK_NAMESPACE, subkey


def _database_exists(session: psycopg.Connection, name: str) -> bool:
    return (
        session.execute("SELECT 1 FROM pg_database WHERE datname = %s", [name]).fetchone()
        is not None
    )


def _prune_old_templates(
    session: psycopg.Connection, prefix: str, keep: str, *, max_cached: int
) -> None:
    rows = session.execute(
        "SELECT datname FROM pg_database WHERE starts_with(datname, %s) ORDER BY oid DESC",
        [prefix],
    ).fetchall()
    kept = 0
    for (datname,) in rows:
        name = str(datname)
        if name == keep:
            kept += 1
            continue
        is_staging = "_tmp_" in name.removeprefix(prefix)
        if not is_staging and kept < max_cached:
            kept += 1
            continue
        try:
            session.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(name)))
        except psycopg.errors.ObjectInUse, psycopg.errors.InvalidCatalogName:
            continue


def cached_migrated_database(
    *,
    rebuild: bool = False,
    max_cached: int = MAX_CACHED_TEMPLATES,
    own_name: str | None = None,
    build: Callable[[str], str] | None = None,
) -> str:
    """Return a schema-keyed migrated template database, building and publishing atomically."""
    connection = connections[DEFAULT_DB_ALIAS]
    owner = str(connection.settings_dict["NAME"]) if own_name is None else own_name
    base_template = str(connection.settings_dict["TEST"].get("TEMPLATE") or "template1")
    with server_session() as session:
        server_info = _server_schema_fingerprint(session, base_template)
        key = migrated_schema_key(server_info, connection=connection)
        prefix = template_database_prefix(owner)
        name = template_database_name(owner, key)
        lock_key = _template_lock_key(name)
        session.execute("SELECT pg_advisory_lock(%s, %s)", lock_key)
        try:
            if rebuild and _database_exists(session, name):
                session.execute(
                    sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
                )
            if _database_exists(session, name):
                return name
            staging = staging_database_name(name)
            builder: Callable[[str], str] = migrated_database if build is None else build
            try:
                built = builder(staging)
                if built != staging:
                    raise RuntimeError(f"Expected staging database {staging!r}, got {built!r}.")
                session.execute(
                    sql.SQL("ALTER DATABASE {} RENAME TO {}").format(
                        sql.Identifier(staging), sql.Identifier(name)
                    )
                )
            except BaseException:
                if not session.closed:
                    session.execute(
                        sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                            sql.Identifier(staging)
                        )
                    )
                raise
            _prune_old_templates(session, prefix, name, max_cached=max_cached)
            return name
        finally:
            if not session.closed:
                session.execute("SELECT pg_advisory_unlock(%s, %s)", lock_key)
