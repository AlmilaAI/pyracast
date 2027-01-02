import re
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from django.db import connection as django_connection
from django.db import transaction
from django.test import override_settings
from django.utils import timezone
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from deploy import bootstrap_database, host_contract, reset_database
from pyracast.accounts.authorization import Member
from pyracast.links.connections import change
from pyracast.links.models import DeviceDay, LinkedHour, SourceAccount, SourceReply
from pyracast.links.runtime import collect
from pyracast.links.simulator import Simulator
from pyracast.plants.capacity import Values
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from tests.support.database_roles import BOOTSTRAP, cluster_roles, server_parameters
from tests.support.database_roles import offline as offline
from tests.support.domain import NOW, established_start, make_system

SALT = bytes(range(16))
CATALOG_SQL = """
SELECT 'role ' || rolname || ' ' || rolsuper || rolcreatedb || rolcreaterole
       || rolreplication || rolbypassrls || rolcanlogin || rolinherit
  FROM pg_roles WHERE rolname IN ('pyracast_owner', 'pyracast_app', 'pyracast_links')
UNION ALL
SELECT 'database ' || coalesce(datacl::text, '') FROM pg_database
 WHERE datname = current_database()
UNION ALL
SELECT 'schema ' || nspowner::regrole || ' ' || coalesce(nspacl::text, '') FROM pg_namespace
 WHERE nspname = 'public'
UNION ALL
SELECT 'default ' || defaclrole::regrole || ' ' || defaclobjtype::text || ' ' || defaclacl::text
  FROM pg_default_acl
UNION ALL
SELECT 'extension ' || extname || ' ' || extnamespace::regnamespace FROM pg_extension
UNION ALL
SELECT 'table ' || relname || ' ' || relowner::regrole || ' ' || coalesce(relacl::text, '')
  FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'S')
ORDER BY 1
"""


@pytest.fixture
def scratch_database() -> Iterator[str]:
    name = f"pyracast_bootstrap_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(**server_parameters("postgres"), autocommit=True) as server:
        server.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        yield name
    finally:
        with psycopg.connect(**server_parameters("postgres"), autocommit=True) as server:
            server.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def provision(database: str) -> list[str]:
    with cluster_roles(), psycopg.connect(**server_parameters(database)) as connection:
        connection.execute(BOOTSTRAP.encode())
        return [row[0] for row in connection.execute(CATALOG_SQL)]


def as_owner(database: str, statement: str) -> None:
    with psycopg.connect(**server_parameters(database)) as connection:
        connection.execute("SET ROLE pyracast_owner")
        connection.execute(statement.encode())


def role_check(database: str) -> None:
    with psycopg.connect(**server_parameters(database), autocommit=True) as connection:
        connection.execute(reset_database.ROLE_CHECK_SQL.encode())


def privileges(database: str, role: str, table: str) -> dict[str, bool]:
    with psycopg.connect(**server_parameters(database)) as connection:
        return {
            privilege: bool(
                connection.execute(
                    "SELECT has_table_privilege(%s, %s, %s)", (role, table, privilege)
                ).fetchone()
                == (True,)
            )
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE")
        }


@contextmanager
def migrated_roles() -> Iterator[None]:
    with cluster_roles(), transaction.atomic(), django_connection.cursor() as cursor:
        # In tests the cluster administrator ran migrations, in production the owner did.
        cursor.execute("SELECT 1 FROM pg_roles WHERE rolname = 'pyracast_owner'")
        if not cursor.fetchone():
            cursor.execute("CREATE ROLE pyracast_owner")
        cursor.execute("ALTER TABLE django_migrations OWNER TO pyracast_owner")
        cursor.execute(BOOTSTRAP)
        yield
        transaction.set_rollback(True)


@pytest.mark.django_db
@override_settings(PYRACAST_PLANT_LINKS=True)
def test_links_collects_under_its_role_on_the_migrated_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = NOW.replace(hour=9, minute=12)
    monkeypatch.setattr(timezone, "now", lambda: now)
    system = make_system(approved=True)
    member = Member(system.member)
    tenant = system.tenant.pk
    plant = create_plant(
        member,
        tenant,
        system.region.pk,
        PlantParameters(name="Site", production_start=established_start()),
        Values(1, 1.2),
    )
    pk = change(member, tenant, "start")
    change(member, tenant, "check", account=pk, revision=SourceAccount.objects.get(pk=pk).revision)
    transport = httpx.MockTransport(Simulator(setup=True))
    with migrated_roles(), django_connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE pyracast_links")
        collect(pk, transport=transport)
        cursor.execute("RESET ROLE")
        listed = SourceAccount.objects.get(pk=pk)
        assert listed.phase == "choose"
        change(
            member,
            tenant,
            "choose",
            account=pk,
            revision=listed.revision,
            choices={"NE=1": plant.pk},
        )
        cursor.execute("SET LOCAL ROLE pyracast_links")
        collect(pk, transport=transport)
        now += timedelta(minutes=15)
        collect(pk, transport=transport)
        now = now.replace(hour=22, minute=30)
        collect(pk, transport=transport)
        cursor.execute("RESET ROLE")
        assert DeviceDay.objects.filter(step=15, revision__gt=1).exists()
        assert DeviceDay.objects.filter(step=5).exists()
        assert LinkedHour.objects.filter(basis="export", mwh__gt=0).exists()
        editions = LinkedHour.objects.filter(grant__plant=plant).order_by("grant_revision")
        revision = editions[0].grant.hour_revision
        assert revision
        assert list(editions.values_list("grant_revision", flat=True)) == list(
            range(1, revision + 1)
        )
        assert SourceReply.objects.filter(endpoint="inventory").exists()
        assert SourceAccount.objects.get(pk=pk).lease_token is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("before", "migrate"),
    [
        (
            "ALTER TABLE links_device RENAME COLUMN repair TO old_repair",
            "ALTER TABLE links_device RENAME COLUMN old_repair TO repair",
        ),
        (
            "ALTER TABLE links_device RENAME COLUMN close_time TO old_close_time",
            "ALTER TABLE links_device RENAME COLUMN old_close_time TO close_time",
        ),
        (
            "ALTER TABLE links_sourcereply RENAME TO old_reply",
            "ALTER TABLE old_reply RENAME TO links_sourcereply",
        ),
    ],
)
def test_links_keeps_serving_grants_until_the_whole_schema_is_ready(
    before: str, migrate: str
) -> None:
    with migrated_roles(), django_connection.cursor() as cursor:
        cursor.execute("REVOKE UPDATE (missing) ON links_sourcegrant FROM pyracast_links")
        cursor.execute(before)
        cursor.execute(BOOTSTRAP)
        rights = """
            SELECT has_column_privilege('pyracast_links', 'links_sourcegrant', 'missing', 'UPDATE'),
                   has_column_privilege('pyracast_links', 'links_sourcegrant', 'progress', 'UPDATE')
        """
        cursor.execute(rights)
        assert cursor.fetchone() == (False, True)
        cursor.execute(migrate)
        cursor.execute(BOOTSTRAP)
        cursor.execute(rights)
        assert cursor.fetchone() == (True, True)


@pytest.mark.django_db
def test_links_privileges_cover_only_collection_even_after_restore() -> None:
    with migrated_roles(), django_connection.cursor() as cursor:
        cursor.execute("GRANT SELECT ON auth_user TO pyracast_links")
        cursor.execute(
            "ALTER DEFAULT PRIVILEGES FOR ROLE pyracast_owner IN SCHEMA public "
            "GRANT SELECT ON TABLES TO pyracast_links"
        )
        cursor.execute("GRANT UPDATE (name) ON plants_plant TO pyracast_links")
        cursor.execute(BOOTSTRAP)
        cursor.execute("SET LOCAL ROLE pyracast_owner")
        cursor.execute("CREATE TABLE links_future (id bigint GENERATED ALWAYS AS IDENTITY)")
        cursor.execute("SET LOCAL ROLE pyracast_links")
        cursor.execute("""
            SELECT relname, privilege FROM pg_class
            CROSS JOIN unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE',
                                    'REFERENCES','TRIGGER','MAINTAIN']) privilege
            WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r','p','v','m','f')
              AND CASE WHEN privilege IN ('SELECT','INSERT','UPDATE','REFERENCES')
                       THEN has_any_column_privilege(oid, privilege)
                       ELSE has_table_privilege(oid, privilege) END
        """)
        assert set(cursor.fetchall()) == {
            (table, privilege)
            for table, rights in {
                "accounts_tenant": "SELECT",
                "plants_plant": "SELECT",
                "regions_region": "SELECT",
                "links_sourceaccount": "SELECT UPDATE",
                "links_sourcegrant": "SELECT UPDATE",
                "links_device": "SELECT INSERT UPDATE",
                "links_deviceday": "SELECT INSERT UPDATE",
                "links_linkedhour": "SELECT INSERT",
                "links_sourcereply": "SELECT INSERT",
            }.items()
            for privilege in rights.split()
        }
        cursor.execute("""
            SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace
              AND CASE WHEN relkind = 'S'
                       THEN has_sequence_privilege(oid, 'SELECT,UPDATE,USAGE') END
        """)
        assert cursor.fetchall() == []
        cursor.execute("""
            SELECT table_name, column_name, privilege_type FROM information_schema.column_privileges
            WHERE table_schema='public' AND grantee=current_user
              AND (table_name NOT LIKE 'links_%'
                   OR table_name='links_sourcereply' AND privilege_type='SELECT'
                   OR table_name='links_sourcegrant'
                   OR privilege_type='UPDATE')
        """)
        assert set(cursor.fetchall()) == {
            (table, column, privilege)
            for table, privilege, columns in [
                ("accounts_tenant", "SELECT", "id deleted_at"),
                ("plants_plant", "SELECT", "id region_id"),
                (
                    "regions_region",
                    "SELECT",
                    "id tenant_id deleted_at status revision approved_revision "
                    "latitude longitude timezone",
                ),
                ("links_sourcereply", "SELECT", "id"),
                ("links_deviceday", "UPDATE", "values revision arrived_at"),
                (
                    "links_device",
                    "UPDATE",
                    "retired_at serial last_seen model rated_kw repair polled_at sample_at "
                    "fresh latest last_data_at missed_since open_time close_time",
                ),
                (
                    "links_sourceaccount",
                    "UPDATE",
                    "phase revision next_attempt accepted_at failure lost_at discovery discard_at "
                    "page secret candidate session expires_at renewing pace status refusal "
                    "attempts lease_token lease_expires_at due_at dispatched_at last_success",
                ),
                (
                    "links_sourcegrant",
                    "SELECT",
                    "id account_id external_id plant_id revoked_at missing refusal progress "
                    "denied_at repaired_at last_data_at last_poll_at missed_since data_since "
                    "login_notice_at permission_notice_at hour_revision",
                ),
                (
                    "links_sourcegrant",
                    "UPDATE",
                    "refusal progress denied_at repaired_at last_data_at last_poll_at "
                    "missed_since missing data_since login_notice_at permission_notice_at "
                    "hour_revision",
                ),
            ]
            for column in columns.split()
        }
        cursor.execute("""
            SELECT has_database_privilege(current_database(), 'CREATE,TEMP'),
                   has_schema_privilege('public','CREATE'),
                   EXISTS (SELECT FROM pg_auth_members WHERE member=current_user::regrole),
                   rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls
            FROM pg_roles WHERE rolname=current_user
        """)
        assert cursor.fetchone() == (False,) * 8


def test_provisioning_converges_and_a_second_run_changes_nothing(scratch_database: str) -> None:
    provision(scratch_database)
    as_owner(
        scratch_database,
        "CREATE TABLE django_migrations (id bigserial PRIMARY KEY, app varchar(255), "
        "name varchar(255), applied timestamptz)",
    )
    as_owner(scratch_database, "CREATE TABLE accounts_probe (id bigserial PRIMARY KEY)")

    converged = provision(scratch_database)

    assert provision(scratch_database) == converged
    assert privileges(scratch_database, "pyracast_app", "django_migrations") == {
        "SELECT": True,
        "INSERT": False,
        "UPDATE": False,
        "DELETE": False,
        "TRUNCATE": False,
    }
    assert privileges(scratch_database, "pyracast_app", "accounts_probe") == {
        "SELECT": True,
        "INSERT": True,
        "UPDATE": True,
        "DELETE": True,
        "TRUNCATE": False,
    }
    with psycopg.connect(**server_parameters(scratch_database)) as connection:
        assert connection.execute(
            "SELECT has_database_privilege('pyracast_owner', current_database(), 'CREATE'), "
            "has_database_privilege('pyracast_app', current_database(), 'CONNECT'), "
            "has_schema_privilege('pyracast_app', 'public', 'CREATE'), "
            "(SELECT nspowner::regrole::text FROM pg_namespace WHERE nspname = 'public'), "
            "EXISTS (SELECT FROM pg_extension WHERE extname = 'btree_gist')"
        ).fetchone() == (False, True, False, "pyracast_owner", True)
        assert (
            connection.execute(
                "SELECT rolsuper, rolcreatedb, rolcreaterole, rolcanlogin FROM pg_roles "
                "WHERE rolname IN ('pyracast_owner', 'pyracast_app')"
            ).fetchall()
            == [(False, False, False, True)] * 2
        )


def test_provisioning_creates_the_statement_statistics_extension(scratch_database: str) -> None:
    provision(scratch_database)
    provision(scratch_database)
    with psycopg.connect(**server_parameters(scratch_database)) as connection:
        assert connection.execute(
            "SELECT extnamespace::regnamespace::text FROM pg_extension "
            "WHERE extname = 'pg_stat_statements'"
        ).fetchall() == [("public",)]


def test_the_application_role_alone_reads_statement_statistics(scratch_database: str) -> None:
    provision(scratch_database)
    provision(scratch_database)
    with psycopg.connect(**server_parameters(scratch_database)) as connection:
        for role, reads in (
            ("pyracast_app", True),
            ("pyracast_owner", False),
            ("pyracast_links", False),
        ):
            assert connection.execute(
                "SELECT has_table_privilege(%s, 'public.pg_stat_statements', 'SELECT'), "
                "has_table_privilege(%s, 'public.pg_stat_statements_info', 'SELECT'), "
                "has_function_privilege(%s, 'public.pg_stat_statements(boolean)', 'EXECUTE'), "
                "has_function_privilege(%s, 'public.pg_stat_statements_info()', 'EXECUTE')",
                (role, role, role, role),
            ).fetchone() == (reads, reads, reads, reads)
        assert connection.execute(
            "SELECT pg_has_role('pyracast_app', 'pg_read_all_stats', 'MEMBER')"
        ).fetchone() == (False,)


def test_provisioned_sessions_write_no_statement_text_into_the_server_log(
    scratch_database: str,
) -> None:
    provision(scratch_database)
    provision(scratch_database)
    with psycopg.connect(**server_parameters(scratch_database)) as connection:
        assert connection.execute(
            "SELECT current_setting('log_min_error_statement'), "
            "current_setting('log_temp_files'), current_setting('log_lock_waits'), "
            "current_setting('track_io_timing')"
        ).fetchone() == ("panic", "16MB", "on", "on")


def test_track_io_timing_survives_the_reset_database_restore_path(
    scratch_database: str,
) -> None:
    provision(scratch_database)
    with psycopg.connect(**server_parameters("postgres"), autocommit=True) as server:
        server.execute(
            sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(scratch_database))
        )
        server.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(scratch_database)))
    with psycopg.connect(**server_parameters(scratch_database)) as connection:
        assert connection.execute("SELECT current_setting('track_io_timing')").fetchone() == (
            "off",
        )
    # Matches reset_database.restore: recreate + provision, restore objects, provision, role check.
    provision(scratch_database)
    as_owner(scratch_database, "CREATE TABLE accounts_probe (id bigserial PRIMARY KEY)")
    provision(scratch_database)
    with psycopg.connect(**server_parameters(scratch_database)) as connection:
        assert connection.execute("SELECT current_setting('track_io_timing')").fetchone() == ("on",)
    role_check(scratch_database)

    with psycopg.connect(**server_parameters("postgres"), autocommit=True) as server:
        server.execute(
            sql.SQL("ALTER DATABASE {} RESET track_io_timing").format(
                sql.Identifier(scratch_database)
            )
        )
    with pytest.raises(psycopg.errors.RaiseException, match="track_io_timing"):
        role_check(scratch_database)


def test_role_check_refuses_runtime_writes_to_the_ledger_until_provisioning_converges(
    scratch_database: str,
) -> None:
    provision(scratch_database)
    as_owner(
        scratch_database,
        "CREATE TABLE django_migrations (id bigserial PRIMARY KEY, app varchar(255), "
        "name varchar(255), applied timestamptz)",
    )
    as_owner(scratch_database, "GRANT INSERT ON django_migrations TO pyracast_app")

    with pytest.raises(psycopg.errors.RaiseException, match="migration ledger"):
        role_check(scratch_database)
    provision(scratch_database)
    role_check(scratch_database)


def test_scram_verifier_matches_the_one_postgresql_computes() -> None:
    role = f"pyracast_scram_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(**server_parameters("postgres")) as connection:
        connection.execute(
            sql.SQL("CREATE ROLE {} PASSWORD 'stored-by-server'").format(sql.Identifier(role))
        )
        (stored,) = connection.execute(
            "SELECT rolpassword FROM pg_authid WHERE rolname = %s", (role,)
        ).fetchone() or (None,)
        verifier = bootstrap_database.scram_verifier("computed-by-client", SALT)
        connection.execute(
            sql.SQL("ALTER ROLE {} PASSWORD {}").format(sql.Identifier(role), sql.Literal(verifier))
        )
        (replaced,) = connection.execute(
            "SELECT rolpassword FROM pg_authid WHERE rolname = %s", (role,)
        ).fetchone() or (None,)
        connection.rollback()

    assert bootstrap_database.scram_matches(stored, "stored-by-server")
    assert not bootstrap_database.scram_matches(stored, "another-password")
    assert replaced == verifier
    assert bootstrap_database.scram_matches(replaced, "computed-by-client")


@pytest.mark.parametrize(
    "stored",
    [
        None,
        "",
        "md5abc",
        "SCRAM-SHA-256$x",
        "SCRAM-SHA-256$1:%$a:b",
        "SCRAM-SHA-256$4096:A$AAAA:AAAA",
    ],
)
def test_an_unreadable_verifier_never_matches(stored: str | None) -> None:
    assert not bootstrap_database.scram_matches(stored, "password")


def test_stale_roles_are_the_given_roles_whose_stored_verifier_does_not_match() -> None:
    owner = bootstrap_database.scram_verifier("owner-password", SALT)
    stored = {"pyracast_owner": owner, "pyracast_app": "SCRAM-SHA-256$4096:AAAA$AAAA:AAAA"}
    passwords = {"pyracast_owner": "owner-password", "pyracast_app": "new-app-password"}

    assert bootstrap_database.stale_roles(
        stored, passwords, ("pyracast_owner", "pyracast_app")
    ) == ["pyracast_app"]
    assert bootstrap_database.stale_roles(stored, passwords, ("pyracast_owner",)) == []
    assert bootstrap_database.stale_roles({}, passwords, ("pyracast_owner",)) == ["pyracast_owner"]


def test_password_statements_render_one_verifier_for_each_given_role() -> None:
    passwords = {"pyracast_owner": "owner-password", "pyracast_app": "new-app-password"}

    statements = bootstrap_database.password_statements(
        ["pyracast_app"], passwords, salt=lambda: SALT
    )

    assert statements == [
        "ALTER ROLE pyracast_app PASSWORD "
        f"'{bootstrap_database.scram_verifier('new-app-password', SALT)}';"
    ]
    assert bootstrap_database.password_statements([], passwords) == []


def test_the_role_files_name_exactly_the_roles_of_the_host_contract() -> None:
    assert bootstrap_database.ROLE_FILES == {
        host_contract.OWNER_ROLE: "migration.env",
        host_contract.RUNTIME_ROLE: "runtime.env",
        host_contract.LINKS_ROLE: "links.env",
    }


def test_the_stored_verifier_query_names_exactly_the_roles_of_the_host_contract() -> None:
    named = re.findall(r"'(\w+)'", bootstrap_database.STORED_VERIFIERS)

    assert sorted(named) == sorted(
        (host_contract.OWNER_ROLE, host_contract.RUNTIME_ROLE, host_contract.LINKS_ROLE)
    )


@pytest.mark.parametrize(
    "password",
    [
        "owner password",
        " tab\tand trailing ",
        "control\x80",
        *(
            "".join(map(chr, points))
            for points in (
                (0x70, 0xDF),
                (0xFF46, 0xFF55, 0xFF4C),
                (0x61, 0xAD, 0x62),
                (0x61, 0xA0, 0x62),
                (0x627, 0x644, 0x639),
                (0x627, 0x61),
                (0x627, 0x31, 0x627),
                (0x61, 0x221),
                (0x200B,),
                (0x61, 0x200B),
                (0xAD,),
                (0x65, 0x301),
                (0x1100, 0x1161),
                (0x61, 0xE000),
                (0x61, 0x1F600),
            )
        ),
    ],
)
def test_scram_verifier_matches_postgresql_for_every_password_it_accepts(password: str) -> None:
    role = f"pyracast_scram_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(**server_parameters("postgres")) as connection:
        connection.execute(
            sql.SQL("CREATE ROLE {} PASSWORD {}").format(
                sql.Identifier(role), sql.Literal(password)
            )
        )
        (stored,) = connection.execute(
            "SELECT rolpassword FROM pg_authid WHERE rolname = %s", (role,)
        ).fetchone() or (None,)
        connection.rollback()

    assert bootstrap_database.scram_matches(stored, password)
    stale = bootstrap_database.stale_roles(
        {"pyracast_app": stored}, {"pyracast_app": password}, ("pyracast_app",)
    )
    assert stale == []


class Psql:
    def __init__(self, stored: str) -> None:
        self.stored = stored
        self.calls: list[tuple[list[str], str | None]] = []

    def __call__(
        self, command: list[str], *, input: str | None = None, **options: Any
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append((command, input))
        return subprocess.CompletedProcess(command, 0, stdout=self.stored if input is None else "")


def environment(directory: Path, app: str = "pyracast_app", owner: str = "pyracast_owner") -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "runtime.env").write_text(f"PGUSER={app}\nPGPASSWORD=app-secret\n")
    (directory / "links.env").write_text("PGUSER=pyracast_links\nPGPASSWORD=links-secret\n")
    (directory / "migration.env").write_text(f"PGUSER={owner}\nPGPASSWORD=owner-secret\n")


def release(root: Path) -> Path:
    (root / "deploy").mkdir(parents=True)
    (root / "deploy/bootstrap.sql").write_text(BOOTSTRAP)
    return root


def test_converge_applies_the_definition_in_one_transaction_without_plaintext(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    environment(tmp_path / "secrets")
    psql = Psql("pyracast_owner\npyracast_app\n")
    monkeypatch.setattr(subprocess, "run", psql)

    changed = bootstrap_database.converge_database(
        release(tmp_path / "release"), tmp_path / "secrets"
    )

    assert changed == ["pyracast_owner", "pyracast_links"]
    (query, _), (apply, script) = psql.calls
    assert "pg_authid" in query[-1]
    assert "--single-transaction" in apply
    assert script is not None
    assert script.startswith(BOOTSTRAP)
    assert script.count("ALTER ROLE pyracast_owner PASSWORD 'SCRAM-SHA-256$4096:") == 1
    assert "ALTER ROLE pyracast_app PASSWORD" not in script
    assert script.count("ALTER ROLE pyracast_links PASSWORD 'SCRAM-SHA-256$4096:") == 1
    assert all(value not in script for value in ("app-secret", "owner-secret", "links-secret"))
    assert "secret" not in script.removeprefix(BOOTSTRAP)
    assert not any("secret" in argument for command, _ in psql.calls for argument in command)


def test_converge_changes_no_password_that_already_verifies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    environment(tmp_path / "secrets")
    stored = "".join(
        f"{role} {bootstrap_database.scram_verifier(password, SALT)}\n"
        for role, password in (
            ("pyracast_owner", "owner-secret"),
            ("pyracast_app", "app-secret"),
            ("pyracast_links", "links-secret"),
        )
    )
    psql = Psql(stored)
    monkeypatch.setattr(subprocess, "run", psql)

    changed = bootstrap_database.converge_database(
        release(tmp_path / "release"), tmp_path / "secrets"
    )

    assert changed == []
    assert psql.calls[-1][1] == BOOTSTRAP


@pytest.mark.parametrize(("app", "owner"), [("postgres", "pyracast_owner"), ("pyracast_app", "x")])
def test_converge_refuses_role_names_outside_the_definition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, app: str, owner: str
) -> None:
    environment(tmp_path / "secrets", app, owner)
    psql = Psql("")
    monkeypatch.setattr(subprocess, "run", psql)

    with pytest.raises(ValueError, match="role names"):
        bootstrap_database.converge_database(release(tmp_path / "release"), tmp_path / "secrets")
    assert psql.calls == []


def test_bootstrap_is_one_idempotent_definition_without_its_own_transaction() -> None:
    statements = [line.strip().upper() for line in BOOTSTRAP.splitlines()]

    assert "BEGIN;" not in statements
    assert "COMMIT;" not in statements
    assert not any(line.startswith("CREATE ROLE ") for line in BOOTSTRAP.splitlines())
    assert "DATABASE pyracast" not in BOOTSTRAP


def log_line(diagnostic: psycopg.errors.Diagnostic) -> str:
    # A parse tree arrives as the detail of its log line.
    return f"{diagnostic.message_primary or ''} {diagnostic.message_detail or ''}"


class ServerPsql:
    # psql opens its session with the startup options of its -d connection string, and -1 sends
    # BEGIN before the script and COMMIT after it.
    def __init__(self, database: str) -> None:
        self.database = database
        self.commands: list[list[str]] = []
        self.scripts: list[str] = []
        self.emitted: list[str] = []

    def record(self, diagnostic: psycopg.errors.Diagnostic) -> None:
        self.emitted.append(log_line(diagnostic))

    def __call__(
        self, command: list[str], *, input: str | None = None, **options: Any
    ) -> subprocess.CompletedProcess[str]:
        self.commands.append(command)
        target = command[command.index("-d") + 1]
        startup = conninfo_to_dict(target).get("options") if "=" in target else None
        parameters = server_parameters(self.database) | ({"options": startup} if startup else {})
        with psycopg.connect(**parameters, autocommit=True) as connection:
            connection.add_notice_handler(self.record)
            if input is None:
                rows = connection.execute(command[-1].encode()).fetchall()
                stdout = "".join(f"{row[0]}\n" for row in rows)
                return subprocess.CompletedProcess(command, 0, stdout=stdout)
            self.scripts.append(input)
            single = "--single-transaction" in command
            if single:
                connection.execute("BEGIN")
            connection.execute(input.encode())
            if single:
                connection.execute("COMMIT")
        return subprocess.CompletedProcess(command, 0, stdout="")


def role_verifier(database: str, role: str = host_contract.RUNTIME_ROLE) -> str | None:
    with psycopg.connect(**server_parameters(database)) as connection:
        (verifier,) = connection.execute(
            "SELECT rolpassword FROM pg_authid WHERE rolname = %s", (role,)
        ).fetchone() or (None,)
    return verifier


def set_role_verifier(
    database: str, verifier: str | None, role: str = host_contract.RUNTIME_ROLE
) -> list[str]:
    emitted: list[str] = []
    parameters = server_parameters(database) | {"options": bootstrap_database.UNLOGGED}
    with psycopg.connect(**parameters, autocommit=True) as connection:
        connection.add_notice_handler(lambda diagnostic: emitted.append(log_line(diagnostic)))
        connection.execute(
            sql.SQL("ALTER ROLE {} PASSWORD {}").format(sql.Identifier(role), sql.Literal(verifier))
        )
    return emitted


@pytest.fixture
def runtime_role(scratch_database: str) -> Iterator[str]:
    provision(scratch_database)
    with cluster_roles():
        original = role_verifier(scratch_database)
        links = role_verifier(scratch_database, host_contract.LINKS_ROLE)
        try:
            yield scratch_database
        finally:
            set_role_verifier(scratch_database, original)
            set_role_verifier(scratch_database, links, host_contract.LINKS_ROLE)


def test_links_can_reconnect_but_cannot_fill_the_database(runtime_role: str) -> None:
    role = host_contract.LINKS_ROLE
    set_role_verifier(runtime_role, bootstrap_database.scram_verifier("links-secret", SALT), role)
    parameters = server_parameters(runtime_role) | {"user": role, "password": "links-secret"}
    with psycopg.connect(**parameters) as worker, psycopg.connect(**parameters):
        assert worker.execute("SELECT current_user").fetchone() == (role,)
        with pytest.raises(psycopg.OperationalError, match="too many connections"):
            psycopg.connect(**parameters).close()


def test_first_links_password_needs_no_drain_and_rotation_waits_for_it(
    runtime_role: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = release(tmp_path / "release")
    directory = tmp_path / "secrets"
    environment(directory)
    role = host_contract.LINKS_ROLE
    set_role_verifier(runtime_role, None, role)
    set_role_verifier(runtime_role, bootstrap_database.scram_verifier("app-secret", SALT))
    owner = role_verifier(runtime_role, host_contract.OWNER_ROLE)
    monkeypatch.setattr(subprocess, "run", ServerPsql(runtime_role))
    try:
        assert role in bootstrap_database.converge_database(target, directory)
        assert bootstrap_database.runtime_current(target, directory)
        (directory / "links.env").write_text("PGUSER=pyracast_links\nPGPASSWORD=rotated\n")
        assert bootstrap_database.converge_database(target, directory) == []
        assert not bootstrap_database.runtime_current(target, directory)
        assert bootstrap_database.switch_runtime(target, directory)
        assert bootstrap_database.runtime_current(target, directory)
        assert bootstrap_database.scram_matches(role_verifier(runtime_role, role), "rotated")
    finally:
        set_role_verifier(runtime_role, owner, host_contract.OWNER_ROLE)


@pytest.mark.parametrize("previous", [None, "previous-runtime-password"])
def test_the_runtime_password_switch_sets_the_secret_once_and_keeps_nothing_else(
    runtime_role: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, previous: str | None
) -> None:
    set_role_verifier(runtime_role, previous and bootstrap_database.scram_verifier(previous, SALT))
    environment(tmp_path / "secrets")
    psql = ServerPsql(runtime_role)
    monkeypatch.setattr(subprocess, "run", psql)
    target = release(tmp_path / "release")
    before = sorted(tmp_path.rglob("*"))

    assert not bootstrap_database.runtime_current(target, tmp_path / "secrets")
    assert bootstrap_database.switch_runtime(target, tmp_path / "secrets")
    assert bootstrap_database.runtime_current(target, tmp_path / "secrets")
    switched = role_verifier(runtime_role)
    assert bootstrap_database.scram_matches(switched, "app-secret")
    assert not bootstrap_database.switch_runtime(target, tmp_path / "secrets")
    assert role_verifier(runtime_role) == switched
    assert sorted(tmp_path.rglob("*")) == before
    assert not any("app-secret" in script for script in psql.scripts)


# Sessions inherit these from the database, as they would from postgresql.conf or ALTER SYSTEM;
# client_min_messages sends each log line the server writes for a session to its client too.
INHERITED_LOGGING = {
    "log_statement": "all",
    "log_min_duration_statement": "0",
    "log_min_duration_sample": "0",
    "log_transaction_sample_rate": "1",
    "debug_print_parse": "on",
    "client_min_messages": "log",
}


@pytest.fixture
def logging_database(scratch_database: str) -> Iterator[str]:
    provision(scratch_database)
    with psycopg.connect(**server_parameters("postgres"), autocommit=True) as server:
        for name, value in INHERITED_LOGGING.items():
            server.execute(
                sql.SQL("ALTER DATABASE {} SET {} = {}").format(
                    sql.Identifier(scratch_database), sql.Identifier(name), sql.Literal(value)
                )
            )
    with cluster_roles():
        roles = bootstrap_database.ROLE_FILES
        originals = {role: role_verifier(scratch_database, role) for role in roles}
        try:
            yield scratch_database
        finally:
            for role, verifier in originals.items():
                set_role_verifier(scratch_database, verifier, role)


@pytest.mark.parametrize(
    ("step", "role", "secret"),
    [
        ("converge", "pyracast_owner", "owner-secret"),
        ("switch", "pyracast_app", "app-secret"),
        ("switch", "pyracast_links", "links-secret"),
    ],
)
def test_password_changes_run_in_a_session_whose_statements_postgresql_never_logs(
    logging_database: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
    role: str,
    secret: str,
) -> None:
    control = ServerPsql(logging_database)
    control(["psql", "-d", "pyracast", "-Atc", "SELECT 'logged-control'"])
    assert any("logged-control" in line for line in control.emitted)
    set_role_verifier(logging_database, None, role)
    environment(tmp_path / "secrets")
    psql = ServerPsql(logging_database)
    monkeypatch.setattr(subprocess, "run", psql)
    target = release(tmp_path / "release")

    if step == "converge":
        bootstrap_database.converge_database(target, tmp_path / "secrets")
    else:
        bootstrap_database.switch_runtime(target, tmp_path / "secrets")

    assert bootstrap_database.scram_matches(role_verifier(logging_database, role), secret)
    leaked = re.compile("scram|secret", re.IGNORECASE)
    assert [line for line in psql.emitted if leaked.search(line)] == []
    assert not any("SCRAM" in argument for command in psql.commands for argument in command)


@pytest.mark.parametrize(
    "role", sorted((host_contract.OWNER_ROLE, host_contract.RUNTIME_ROLE, host_contract.LINKS_ROLE))
)
def test_restoring_a_role_verifier_logs_nothing_where_every_statement_is_logged(
    logging_database: str, role: str
) -> None:
    control = ServerPsql(logging_database)
    control(["psql", "-d", "pyracast", "-Atc", "SELECT 'logged-control'"])
    assert any("logged-control" in line for line in control.emitted)
    verifier = bootstrap_database.scram_verifier("restored-secret", SALT)

    emitted = set_role_verifier(logging_database, verifier, role)

    assert role_verifier(logging_database, role) == verifier
    assert [line for line in emitted if "SCRAM-SHA-256" in line] == []


def test_switch_refuses_a_runtime_role_outside_the_definition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    environment(tmp_path / "secrets", app="postgres")
    psql = Psql("")
    monkeypatch.setattr(subprocess, "run", psql)

    with pytest.raises(ValueError, match="role names"):
        bootstrap_database.switch_runtime(release(tmp_path / "release"), tmp_path / "secrets")
    assert psql.calls == []


@pytest.mark.parametrize(
    ("step", "function"), [("converge", "converge_database"), ("switch-runtime", "switch_runtime")]
)
def test_command_line_runs_each_step(
    monkeypatch: pytest.MonkeyPatch, step: str, function: str
) -> None:
    calls: list[tuple[str, ...]] = []

    def recorder(name: str) -> Callable[..., list[str]]:
        def record(*paths: Path) -> list[str]:
            calls.append((name, *map(str, paths)))
            return []

        return record

    for name in ("converge_database", "switch_runtime"):
        monkeypatch.setattr(bootstrap_database, name, recorder(name))
    monkeypatch.setattr(sys, "argv", ["bootstrap_database.py", step, "release", "secrets"])

    bootstrap_database.main()

    assert calls == [(function, "release", "secrets")]


def test_converge_names_each_role_whose_password_it_changed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        bootstrap_database,
        "converge_database",
        lambda _release, _secrets: ["pyracast_owner", "pyracast_app"],
    )
    monkeypatch.setattr(sys, "argv", ["bootstrap_database.py", "converge", "release", "secrets"])

    bootstrap_database.main()

    assert capsys.readouterr().out == "pyracast_owner\npyracast_app\n"


@pytest.mark.parametrize("current", [True, False])
def test_the_installer_reads_an_outdated_runtime_password_from_the_exit_status(
    monkeypatch: pytest.MonkeyPatch, current: bool
) -> None:
    monkeypatch.setattr(bootstrap_database, "runtime_current", lambda _release, _secrets: current)
    monkeypatch.setattr(
        sys, "argv", ["bootstrap_database.py", "runtime-current", "release", "secrets"]
    )

    if current:
        bootstrap_database.main()
    else:
        with pytest.raises(SystemExit) as outdated:
            bootstrap_database.main()
        assert outdated.value.code == 1


def test_converge_prints_exactly_the_changed_role_names_and_no_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    environment(tmp_path / "secrets")
    monkeypatch.setattr(subprocess, "run", Psql(""))
    target = release(tmp_path / "release")
    monkeypatch.setattr(
        sys, "argv", ["bootstrap_database.py", "converge", str(target), str(tmp_path / "secrets")]
    )

    bootstrap_database.main()

    printed = capsys.readouterr()
    assert printed.out == "pyracast_owner\npyracast_links\n"
    assert re.search("secret|scram|password", printed.out + printed.err, re.IGNORECASE) is None
