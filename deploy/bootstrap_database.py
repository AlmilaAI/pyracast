# ruff: noqa: S603 -- Fixed Docker executables with argument lists; no shell interpolation.
import argparse
import base64
import hashlib
import hmac
import os
import re
import stringprep
import subprocess
import sys
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deploy.host_contract import LINKS_ROLE, OWNER_ROLE, RUNTIME_ROLE

RUNTIME_ROLES = (RUNTIME_ROLE, LINKS_ROLE)
ROLE_FILES: Mapping[str, str] = {
    OWNER_ROLE: "migration.env",
    RUNTIME_ROLE: "runtime.env",
    LINKS_ROLE: "links.env",
}
# PostgreSQL's default. The client computes the verifier the server would, so the plaintext never
# reaches the server or its logs.
ITERATIONS = 4096
PROHIBITED = (
    stringprep.in_table_a1,
    stringprep.in_table_c12,
    stringprep.in_table_c21_c22,
    stringprep.in_table_c3,
    stringprep.in_table_c4,
    stringprep.in_table_c5,
    stringprep.in_table_c6,
    stringprep.in_table_c7,
    stringprep.in_table_c8,
    stringprep.in_table_c9,
)
VERIFIER = re.compile(
    r"SCRAM-SHA-256\$(\d+):([A-Za-z0-9+/=]+)\$([A-Za-z0-9+/=]+):([A-Za-z0-9+/=]+)"
)
# Startup options of the psql session: they hold before its first transaction, whose sampling
# PostgreSQL decides at BEGIN, so no statement text, parse tree or failing statement with a
# verifier reaches the server log, whatever the server configuration sets.
UNLOGGED = (
    "-c log_statement=none -c log_min_error_statement=panic -c log_min_duration_statement=-1 "
    "-c log_min_duration_sample=-1 -c log_transaction_sample_rate=0 -c debug_print_parse=off "
    "-c debug_print_rewritten=off -c debug_print_plan=off"
)
STORED_VERIFIERS = (
    "SELECT rolname || ' ' || coalesce(rolpassword, '') FROM pg_authid "
    "WHERE rolname IN ('pyracast_owner', 'pyracast_app', 'pyracast_links')"
)


def read_environment(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text().splitlines() if line)


def saslprep(password: str) -> str:
    # PostgreSQL's pg_saslprep: ASCII passes unchanged, and a password SASLprep (RFC 4013) refuses
    # is hashed as given.
    if password.isascii():
        return password
    mapped = "".join(
        " " if stringprep.in_table_c12(character) else character
        for character in password
        if stringprep.in_table_c12(character) or not stringprep.in_table_b1(character)
    )
    prepared = unicodedata.ucd_3_2_0.normalize("NFKC", mapped)
    if not prepared or any(table(character) for character in prepared for table in PROHIBITED):
        return password
    if any(stringprep.in_table_d1(character) for character in prepared) and (
        any(stringprep.in_table_d2(character) for character in prepared)
        or not stringprep.in_table_d1(prepared[0])
        or not stringprep.in_table_d1(prepared[-1])
    ):
        return password
    return prepared


def scram_keys(password: str, salt: bytes, iterations: int) -> tuple[bytes, bytes]:
    salted = hashlib.pbkdf2_hmac("sha256", saslprep(password).encode(), salt, iterations)
    client = hmac.digest(salted, b"Client Key", "sha256")
    return hashlib.sha256(client).digest(), hmac.digest(salted, b"Server Key", "sha256")


def scram_verifier(password: str, salt: bytes, iterations: int = ITERATIONS) -> str:
    stored, server = scram_keys(password, salt, iterations)
    encoded = (base64.b64encode(value).decode() for value in (salt, stored, server))
    return "SCRAM-SHA-256${}:{}${}:{}".format(iterations, *encoded)


def scram_matches(verifier: str | None, password: str) -> bool:
    match = VERIFIER.fullmatch(verifier or "")
    if match is None:
        return False
    try:
        salt, stored, server = (
            base64.b64decode(value, validate=True) for value in match.groups()[1:]
        )
    except ValueError:
        return False
    expected = scram_keys(password, salt, int(match[1]))
    return hmac.compare_digest(expected[0], stored) and hmac.compare_digest(expected[1], server)


def stale_roles(
    stored: Mapping[str, str | None], passwords: Mapping[str, str], roles: Sequence[str]
) -> list[str]:
    return [role for role in roles if not scram_matches(stored.get(role), passwords[role])]


def password_statements(
    roles: Iterable[str],
    passwords: Mapping[str, str],
    salt: Callable[[], bytes] = lambda: os.urandom(16),
) -> list[str]:
    return [
        f"ALTER ROLE {role} PASSWORD '{scram_verifier(passwords[role], salt())}';" for role in roles
    ]


def script(statements: Iterable[str]) -> str:
    return "".join(f"{statement}\n" for statement in statements)


def role_passwords(directory: Path, roles: Iterable[str]) -> dict[str, str]:
    passwords = {}
    for role in roles:
        values = read_environment(directory / ROLE_FILES[role])
        if values.get("PGUSER") != role:
            raise ValueError("Database role names must match the provisioning definition.")
        passwords[role] = values["PGPASSWORD"]
    return passwords


def psql_command(release: Path) -> list[str]:
    return [
        "docker",
        "compose",
        "--env-file",
        str(release / "deploy/release.env"),
        "-f",
        str(release / "deploy/compose.yaml"),
        "exec",
        "-T",
        "postgres",
        "psql",
        "-X",
        "-v",
        "ON_ERROR_STOP=1",
        "-U",
        "postgres",
        "-d",
        f"dbname=pyracast options='{UNLOGGED}'",
    ]


def stored_verifiers(psql: list[str]) -> dict[str, str | None]:
    listed = subprocess.run(
        [*psql, "-Atc", STORED_VERIFIERS], check=True, capture_output=True, text=True
    )
    return {
        role: verifier or None
        for role, _, verifier in (line.partition(" ") for line in listed.stdout.splitlines())
    }


def apply(psql: list[str], statements: str) -> None:
    subprocess.run(
        [*psql, "--single-transaction"],
        input=statements,
        text=True,
        check=True,
        capture_output=True,
    )


def converge_database(release: Path, directory: Path) -> list[str]:
    # Validate every file before maintenance. Only switch_runtime may rotate a serving login.
    passwords = role_passwords(directory, ROLE_FILES)
    psql = psql_command(release)
    stored = stored_verifiers(psql)
    # A new login has no running clients. Initialize it even on a light release.
    roles = (OWNER_ROLE,) if stored.get(LINKS_ROLE) else (OWNER_ROLE, LINKS_ROLE)
    changed = stale_roles(stored, passwords, roles)
    definition = (release / "deploy/bootstrap.sql").read_text()
    apply(psql, definition + script(password_statements(changed, passwords)))
    return changed


def runtime_current(release: Path, directory: Path) -> bool:
    passwords = role_passwords(directory, RUNTIME_ROLES)
    stored = stored_verifiers(psql_command(release))
    return not stale_roles(stored, passwords, RUNTIME_ROLES)


def switch_runtime(release: Path, directory: Path) -> bool:
    passwords = role_passwords(directory, RUNTIME_ROLES)
    psql = psql_command(release)
    changed = stale_roles(stored_verifiers(psql), passwords, RUNTIME_ROLES)
    if changed:
        apply(psql, script(password_statements(changed, passwords)))
    return bool(changed)


def main() -> None:
    parser = argparse.ArgumentParser()
    steps = parser.add_subparsers(dest="step", required=True)
    for step in ("converge", "switch-runtime", "runtime-current"):
        command = steps.add_parser(step)
        command.add_argument("release", type=Path)
        command.add_argument("environment_directory", type=Path)
    arguments = parser.parse_args()
    if arguments.step == "converge":
        for role in converge_database(arguments.release, arguments.environment_directory):
            print(role)
    elif arguments.step == "switch-runtime":
        switch_runtime(arguments.release, arguments.environment_directory)
    elif not runtime_current(arguments.release, arguments.environment_directory):
        raise SystemExit(1)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit(
            "Database provisioning failed; inspect database state and secret configuration."
        ) from None
