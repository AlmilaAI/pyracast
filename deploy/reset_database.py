# ruff: noqa: S603, S607 -- Fixed Docker, curl, gzip, sync and systemctl executables with argument lists.
import argparse
import base64
import dataclasses
import datetime
import gzip
import hashlib
import importlib
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
import zlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from enum import StrEnum
from functools import partial
from pathlib import Path
from types import FrameType
from typing import Any, Literal
from urllib.parse import quote

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deploy.backup import compose_command, upload_backup
from deploy.host import LOCAL_HTTPS_PORT, RELEASE_LOCK, open_lock
from deploy.operations_log import access_token

# The installer's drain order (contract-tested): the producer, the consumers, then the servers
# behind the gateway, which keeps answering with the maintenance notice.
STOP_ORDER = (
    ("660", ("dispatcher",)),
    ("660", ("worker", "background", "notifications")),
    ("100", ("api", "web")),
)
APPLICATION_SERVICES = frozenset(service for _, group in STOP_ORDER for service in group)
SUPPORT_SERVICES = ("postgres", "rabbitmq")
OBJECT_PATTERN = re.compile(r"postgres/[A-Za-z0-9/_.-]+\.dump")
PRERESET = "-prereset-"
# A Release job's run: <commit>-<run id>-<run attempt>.
RUN = re.compile(r"[0-9a-f]{40}-[0-9]+-[0-9]+")
WITHDRAWN = "withdrawn"
# install-release.sh names a release directory <commit>-<image digest prefix>.
RELEASE_NAME = re.compile(r"[0-9a-f]{40}-[0-9a-f]{12}")
MARKER_DIGEST = re.compile(r"[0-9a-f]{64}")
UNREADABLE_EVIDENCE = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    subprocess.SubprocessError,
)
# Seconds a read-only Docker inspection may take; it runs under the release lock.
INSPECTION_TIMEOUT = 30
SERVICE_LABEL = "com.docker.compose.service"
ONE_OFF_LABEL = "com.docker.compose.oneoff"
RELEASE_FORWARD = (
    "A broker image other than the previous release's may have opened the broker data in this "
    "maintenance, and RabbitMQ does not guarantee downgrades: abort and restore would start the "
    "previous broker on that data. Release the same revision or a forward fix."
)
BUCKET_PATTERN = re.compile(r"[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]")
COUNT_SQL = (
    "SELECT c.relname || ' ' || (xpath('/row/n/text()', query_to_xml("
    "format('SELECT count(*) AS n FROM public.%I', c.relname), false, true, '')))[1]::text "
    "FROM pg_class c JOIN pg_namespace s ON s.oid = c.relnamespace "
    "WHERE s.nspname = 'public' AND c.relkind = 'r' ORDER BY c.relname"
)
SOLCAST_COUNT_SQL = (
    "SELECT count(*) FROM forecasts_forecastsnapshot s "
    "JOIN forecasts_collectionjob j ON j.id = s.job_id "
    "JOIN connections_sitebinding b ON b.id = j.binding_id "
    "JOIN connections_provideraccount a ON a.id = b.provider_account_id "
    "WHERE a.provider = 'solcast'"
)
# Same filter as SOLCAST_COUNT_SQL. CSV with control-byte delimiter and quote never quotes JSON
# text, so each line is the JSON as is.
SOLCAST_EXPORT_SQL = (
    "COPY (SELECT row_to_json(e) FROM (SELECT s.id, a.provider, s.source_kind, j.endpoint, "
    "s.issued_at, s.collected_at, s.available_at, s.coverage_start, s.coverage_end, "
    "s.raw_payload, s.normalized_intervals, ARRAY(SELECT DISTINCT c.plant_id "
    "FROM plants_plantconfiguration c WHERE c.binding_id = b.id ORDER BY c.plant_id) "
    "AS plant_ids, row_to_json(j) AS job, row_to_json(b) AS binding "
    "FROM forecasts_forecastsnapshot s "
    "JOIN forecasts_collectionjob j ON j.id = s.job_id "
    "JOIN connections_sitebinding b ON b.id = j.binding_id "
    "JOIN connections_provideraccount a ON a.id = b.provider_account_id "
    "WHERE a.provider = 'solcast') e ORDER BY e.id) "
    "TO STDOUT WITH (FORMAT csv, DELIMITER E'\\x02', QUOTE E'\\x01', ENCODING 'UTF8')"
)
ROLE_CHECK_SQL = """DO $$
BEGIN
  IF NOT has_database_privilege('pyracast_app', current_database(), 'CONNECT') THEN
    RAISE EXCEPTION 'pyracast_app cannot connect to database pyracast';
  END IF;
  IF has_database_privilege('pyracast_owner', current_database(), 'CREATE') THEN
    RAISE EXCEPTION 'pyracast_owner keeps CREATE on database pyracast';
  END IF;
  IF NOT EXISTS (SELECT FROM pg_extension WHERE extname = 'btree_gist') THEN
    RAISE EXCEPTION 'extension btree_gist is missing';
  END IF;
  IF EXISTS (SELECT FROM pg_tables WHERE schemaname = 'public'
             AND tableowner <> 'pyracast_owner') THEN
    RAISE EXCEPTION 'a table in schema public is not owned by pyracast_owner';
  END IF;
  IF EXISTS (SELECT FROM pg_tables WHERE schemaname = 'public'
             AND NOT has_table_privilege('pyracast_app', format('%I.%I', schemaname, tablename),
                                         'SELECT')) THEN
    RAISE EXCEPTION 'pyracast_app cannot read every table in schema public';
  END IF;
  IF to_regclass('public.django_migrations') IS NOT NULL
     AND has_table_privilege('pyracast_app', 'public.django_migrations',
                             'INSERT, UPDATE, DELETE, TRUNCATE') THEN
    RAISE EXCEPTION 'pyracast_app can write the migration ledger';
  END IF;
END $$;
BEGIN;
SET ROLE pyracast_owner;
CREATE TABLE pyracast_reset_probe (id integer);
ROLLBACK;
"""
# The one-off shares the throwaway's network namespace, which has no route to the live database.
THROWAWAY_CLIENT = """services:
  api:
    network_mode: container:{container}
    networks: !reset []
    environment:
      PGHOST: 127.0.0.1
      PGPORT: "5432"
"""
CONNECT_CHECK = (
    "import django; django.setup(); "
    "from django.db import connection; connection.ensure_connection()"
)


class RefusedError(Exception):
    pass


type MarkerState = Literal["held", "foreign", "missing", "unknown"]
type SignalHandler = Callable[[int, FrameType | None], object] | int | signal.Handlers | None

MARKER_REPORT: dict[MarkerState, str] = {
    "held": "The maintenance marker {marker} is present and holds {identity}.",
    "foreign": "The maintenance marker {marker} is present but does not hold {identity}.",
    "missing": "The maintenance marker {marker} is missing.",
    "unknown": "The maintenance marker {marker} could not be read.",
}


def describe(error: BaseException) -> str:
    text = str(error) or type(error).__name__
    if (
        isinstance(error, subprocess.CalledProcessError | subprocess.TimeoutExpired)
        and error.stderr
    ):
        detail = error.stderr
        if isinstance(detail, bytes):  # TimeoutExpired keeps raw bytes even with text=True.
            detail = detail.decode(errors="replace")
        text += "\n" + detail.strip()[-2000:]
    return text


def outcome(what: str, error: BaseException) -> str:
    if isinstance(error, KeyboardInterrupt):
        return f"{what} was interrupted."
    return f"{what} failed: {describe(error)}"


class StartFailedError(RuntimeError):
    def __init__(
        self,
        failure: BaseException,
        problems: list[tuple[str, BaseException]],
        identity: str,
        marker: MarkerState,
        running: set[str] | None,
        signals: list[str],
        handlers: dict[signal.Signals, SignalHandler],
    ) -> None:
        super().__init__(describe(failure))
        self.failure = failure
        self.problems = problems
        self.identity = identity
        self.marker = marker
        self.running = running
        self.signals = signals
        self.handlers = handlers

    @property
    def interrupted(self) -> bool:
        errors = [self.failure, *(error for _, error in self.problems)]
        return bool(self.signals) or any(isinstance(error, KeyboardInterrupt) for error in errors)


@dataclasses.dataclass(frozen=True)
class Session:
    """One maintenance window: valid only while the marker still holds its identity."""

    marker: str
    object: str
    release: str
    replaced: bool
    restoring: bool = False
    # The release directory whose migration the session guards, written before each migrate.
    target: str | None = None
    # True only while no application served this database since `object` was dumped; anything
    # else makes a restore of `object` hold mail and scheduled work until a person lifts it.
    quiet_since_dump: bool = False

    @property
    def database_changed(self) -> bool:
        return self.replaced or self.restoring


SESSION_FIELDS = frozenset(field.name for field in dataclasses.fields(Session))


@dataclasses.dataclass(frozen=True)
class Host:
    config: Path
    release: Path
    bucket: str
    runtime_version: str
    marker: Path = Path("/var/lib/pyracast/release-blocked")
    lock: Path = RELEASE_LOCK
    state: Path = Path("/var/lib/pyracast/reset")
    environment: Path = Path("/run/pyracast")

    @property
    def release_name(self) -> str:
        # Resolved at each read: current can move between two reads.
        return self.release.resolve().name

    @property
    def one_off_lock(self) -> Path:
        return self.lock.with_name("one-off.lock")

    @property
    def release_run(self) -> Path:
        return self.marker.with_name("release-run")

    @property
    def session(self) -> Path:
        return self.state / "session.json"

    def command(self, arguments: str) -> str:
        return f"python3 {self.release}/deploy/reset_database.py {self.config} {arguments}"


@dataclasses.dataclass(frozen=True)
class SolcastExport:
    object: str
    sha256: str
    rows: int


@dataclasses.dataclass(frozen=True)
class Record:
    object: str
    sha256: str
    counts: dict[str, int]
    solcast: SolcastExport | None = None


def load_host(config_path: Path) -> Host:
    config = json.loads(config_path.read_text())
    bucket = config["backup_bucket"]
    if not BUCKET_PATTERN.fullmatch(bucket):
        raise ValueError("Invalid backup bucket.")
    return Host(
        config=config_path,
        release=Path("/opt/pyracast/current"),
        bucket=bucket,
        runtime_version=str(config["runtime_secret_version"]),
    )


def step(message: str) -> None:
    print(f"==> {message}", flush=True)


def print_safely(text: str, *, error: bool = False) -> None:
    with suppress(OSError, ValueError):
        print(text, file=sys.stderr if error else sys.stdout, flush=True)


def cleanup_step(message: str) -> None:
    print_safely(f"==> {message}")


def compose(host: Host) -> list[str]:
    return compose_command(host.release)


def capture(command: list[str], *, script: str = "", timeout: int = 1200) -> str:
    return subprocess.run(
        command, input=script, check=True, capture_output=True, text=True, timeout=timeout
    ).stdout


def psql(host: Host, database: str, *arguments: str, script: str = "") -> str:
    command = [*compose(host), "exec", "-T", "postgres", "psql", "-X", "-v", "ON_ERROR_STOP=1"]
    return capture([*command, "-U", "postgres", "-d", database, *arguments], script=script)


def parse_counts(output: str) -> dict[str, int]:
    rows = (line.rsplit(" ", 1) for line in output.splitlines() if line.strip())
    return {name: int(count) for name, count in rows}


def table_counts(host: Host) -> dict[str, int]:
    return parse_counts(psql(host, "pyracast", "-At", "-c", COUNT_SQL))


def require_equal_counts(expected: dict[str, int], actual: dict[str, int], what: str) -> None:
    differences = [
        f"{name}: expected {expected.get(name)}, found {actual.get(name)}"
        for name in sorted(expected.keys() | actual.keys())
        if expected.get(name) != actual.get(name)
    ]
    if differences:
        raise RuntimeError(f"{what} row counts differ: " + "; ".join(differences))


def file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def archive_path(host: Host, name: str) -> Path:
    return host.state / name.rsplit("/", 1)[-1]


def record_path(host: Host, name: str) -> Path:
    return archive_path(host, name).with_suffix(".json")


def sync(path: Path) -> None:
    subprocess.run(["sync", "-f", str(path)], check=True)


def write_synced(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".next")
    temporary.write_text(text)
    temporary.replace(path)
    sync(path)
    sync(path.parent)


def save_record(host: Host, record: Record) -> None:
    text = json.dumps(dataclasses.asdict(record), indent=2, sort_keys=True)
    write_synced(record_path(host, record.object), text)


def load_record(host: Host, name: str) -> Record | None:
    path = record_path(host, name)
    if not path.is_file():
        return None
    data = json.loads(path.read_text())
    counts = {str(table): int(count) for table, count in data["counts"].items()}
    export = data.get("solcast")
    solcast = (
        None
        if export is None
        else SolcastExport(
            object=str(export["object"]), sha256=str(export["sha256"]), rows=int(export["rows"])
        )
    )
    return Record(
        object=str(data["object"]), sha256=str(data["sha256"]), counts=counts, solcast=solcast
    )


def require_object_name(name: str) -> None:
    if not OBJECT_PATTERN.fullmatch(name):
        raise RefusedError(f"{name!r} is not a PostgreSQL archive object name (postgres/....dump).")


def require_kept(path: Path, sha256: str, what: str) -> None:
    if not path.is_file():
        raise RefusedError(
            f"The verified {what} {path} is missing; copy it back to that path first."
        )
    if file_sha256(path) != sha256:
        raise RefusedError(f"The {what} {path} no longer matches its recorded SHA-256 {sha256}.")


def verified_record(host: Host, name: str) -> tuple[Record, Path]:
    record = load_record(host, name)
    if record is None:
        raise RefusedError(
            f"No verified archive {name} on this host. "
            "Name the object exactly as prepare printed it."
        )
    if record.object != name:
        raise RefusedError(
            f"The archive kept as {archive_path(host, name)} is {record.object}, not {name}."
        )
    archive = archive_path(host, name)
    require_kept(archive, record.sha256, "archive")
    if PRERESET in name:
        if record.solcast is None:
            raise RefusedError(
                f"The record of {name} names no verified Solcast export; "
                "prepare keeps one beside each pre-reset archive."
            )
        export = archive_path(host, record.solcast.object)
        require_kept(export, record.solcast.sha256, "Solcast export")
    return record, archive


def release_values(host: Host) -> dict[str, str]:
    lines = (host.release / "deploy/release.env").read_text().splitlines()
    return dict(line.split("=", 1) for line in lines if line)


def site_ready(host: Host, attempts: int) -> bool:
    site = release_values(host)["SITE_ADDRESS"]
    result = subprocess.run(
        [
            "curl",
            "--fail",
            "--silent",
            "--show-error",
            "--noproxy",
            "*",
            "--connect-timeout",
            "5",
            "--max-time",
            "10",
            "--retry",
            str(attempts),
            "--retry-delay",
            "5",
            "--retry-max-time",
            "180",
            "--retry-all-errors",
            "--resolve",
            f"{site}:{LOCAL_HTTPS_PORT}:127.0.0.1",
            f"https://{site}:{LOCAL_HTTPS_PORT}/health/ready/",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0 and result.stdout.strip() == "ok"


@contextmanager
def exclusive_lock(path: Path, busy: str) -> Iterator[None]:
    locks = importlib.import_module("fcntl")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open_lock(path) as handle:
        try:
            locks.flock(handle, locks.LOCK_EX | locks.LOCK_NB)
        except BlockingIOError:
            raise RefusedError(busy) from None
        yield


@contextmanager
def release_lock(host: Host) -> Iterator[None]:
    with exclusive_lock(
        host.lock,
        "Another release, backup or watchdog operation holds the release lock; "
        "wait a minute and run the same command again.",
    ):
        yield


@contextmanager
def database_locks(host: Host) -> Iterator[None]:
    """Keeps releases and the one-offs of deploy/one-off.sh away until the command ends."""
    with (
        release_lock(host),
        exclusive_lock(
            host.one_off_lock,
            "A one-off command still runs; let it end and run the same command again.",
        ),
    ):
        require_no_orphaned_one_off()
        yield


def require_no_orphaned_one_off() -> None:
    """Refuses an api one-off that runs outside the one-off lock: its client died, or a bare
    compose run started it. A rehearsal probe's database is a throwaway."""
    listed = capture(
        [
            "docker",
            "ps",
            "--filter",
            "label=com.docker.compose.project=pyracast",
            "--filter",
            "label=com.docker.compose.service=api",
            "--filter",
            "label=com.docker.compose.oneoff=True",
            "--format",
            '{{.Names}} {{.Label "pyracast.rehearsal"}}',
        ],
        timeout=INSPECTION_TIMEOUT,
    )
    containers = [line.split() for line in listed.splitlines()]
    names = [name for name, *rehearsal in containers if rehearsal != ["true"]]
    if names:
        raise RefusedError(
            f"An api one-off container still runs: {', '.join(names)}. Let it end or stop it, "
            "then run the same command again."
        )


def current_session(host: Host) -> Session | None:
    # The installer touches an existing marker and removes it after a successful release, so a
    # session whose identity the marker no longer holds belongs to a maintenance that has ended.
    if not host.session.is_file() or not host.marker.is_file():
        return None
    # A newer installer may write fields this release does not declare; they are ignored.
    data = json.loads(host.session.read_text())
    if not isinstance(data, dict):
        raise TypeError("the session is not a JSON object")
    session = Session(**{key: value for key, value in data.items() if key in SESSION_FIELDS})
    if not isinstance(session.marker, str):
        raise TypeError("the session names no marker identity")
    return session if host.marker.read_text().strip() == session.marker else None


def session_record(session: Session) -> dict[str, object]:
    # Helpers released before these fields refuse restoring, so each is written only when set.
    record = dataclasses.asdict(session)
    if not session.restoring:
        del record["restoring"]
    if session.target is None:
        del record["target"]
    if session.quiet_since_dump is not True:
        del record["quiet_since_dump"]
    return record


def save_session(host: Host, session: Session) -> None:
    write_synced(host.session, json.dumps(session_record(session), indent=2, sort_keys=True))


@dataclasses.dataclass(frozen=True)
class RunClaim:
    """`RUN`, written by admit; `withdrawn RUN`, that run's claim ended by a helper command;
    `withdrawn`, an ended claim that names no run (written by helpers before the run was named)."""

    run: str | None
    withdrawn: bool


def read_release_run(host: Host) -> RunClaim | None:
    """Raises ValueError for content that is no claim."""
    try:
        content = host.release_run.read_text(encoding="utf-8").removesuffix("\n")
    except FileNotFoundError:
        return None
    match content.split(" "):
        case [run] if RUN.fullmatch(run):
            return RunClaim(run=run, withdrawn=False)
        case [word] if word == WITHDRAWN:
            return RunClaim(run=None, withdrawn=True)
        case [word, run] if word == WITHDRAWN and RUN.fullmatch(run):
            return RunClaim(run=run, withdrawn=True)
    raise ValueError(f"{host.release_run} holds no release run claim")


def claim_release_run(host: Host, run: str) -> None:
    write_synced(host.release_run, f"{run}\n")


def withdraw_release_run(host: Host) -> None:
    # The takeover point of a helper command: from here only the run it names is refused a retry.
    try:
        claim = read_release_run(host)
    except ValueError:
        return
    except OSError as error:
        raise RefusedError(
            f"The release run claim {host.release_run} cannot be read ({error}); run the same "
            "command again once it reads."
        ) from error
    if claim is not None and claim.run is not None:
        # Written again when already withdrawn: an earlier command may have stopped before its sync.
        write_synced(host.release_run, f"{WITHDRAWN} {claim.run}\n")


@dataclasses.dataclass(frozen=True)
class BrokerRecord:
    """The broker images that opened the broker data under one marker while current named
    release (None: a record written before records named it)."""

    marker: str
    release: str | None
    images: tuple[str, ...]


class BrokerVerdict(StrEnum):
    UNCHANGED = "unchanged"
    OTHER_IMAGE = "other_image"
    NO_SERVICE_CONTAINER = "no_service_container"
    UNREADABLE = "unreadable"


@dataclasses.dataclass(frozen=True)
class BrokerEvidence:
    verdict: BrokerVerdict
    detail: str = ""


def deployment_configuration(release: Path) -> dict[str, Any]:
    configuration: dict[str, Any] = json.loads(
        capture(
            [*compose_command(release), "config", "--format", "json", "--no-env-resolution"],
            timeout=INSPECTION_TIMEOUT,
        )
    )
    return configuration


def broker_image(configuration: dict[str, Any]) -> str:
    broker = configuration["services"]["rabbitmq"]["image"]
    if not isinstance(broker, str):
        raise TypeError("the rabbitmq service names no image reference")
    return broker


def broker_path(host: Host) -> Path:
    return host.marker.with_name("broker-opened.json")


def broker_record(host: Host) -> BrokerRecord | None:
    path = broker_path(host)
    if not path.exists():
        return None
    data = json.loads(path.read_text())
    marker, images, release = data["marker"], data["images"], data.get("release")
    if not isinstance(marker, str) or not MARKER_DIGEST.fullmatch(marker):
        raise ValueError("the broker record names no marker digest")
    if "release" in data and not (isinstance(release, str) and RELEASE_NAME.fullmatch(release)):
        raise ValueError("the broker record names no release directory")
    if not isinstance(images, list):
        raise ValueError("the broker record lists no images")
    if not all(isinstance(image, str) for image in images):
        raise ValueError("the broker record lists an image that is not a reference")
    return BrokerRecord(marker=marker, release=release, images=tuple(images))


def recorded_other_image(host: Host, image: str, marker: str) -> bool:
    # Only openings since current last moved decide whether current may start on the data.
    record = broker_record(host)
    return (
        record is not None
        and record.marker == marker
        and record.release in (None, host.release_name)
        and any(item != image for item in record.images)
    )


def broker_containers(host: Host) -> list[dict[str, Any]]:
    listed = capture(
        [*compose(host), "ps", "--all", "--quiet", "rabbitmq"], timeout=INSPECTION_TIMEOUT
    ).split()
    if not listed:
        return []
    containers: list[dict[str, Any]] = json.loads(
        capture(["docker", "inspect", *listed], timeout=INSPECTION_TIMEOUT)
    )
    return containers


def broker_service(container: dict[str, Any]) -> bool:
    # Compose labels a service container oneoff=False and a `compose run` one True; only the
    # explicit value proves the service.
    labels = container["Config"]["Labels"] or {}
    return labels.get(SERVICE_LABEL) == "rabbitmq" and labels.get(ONE_OFF_LABEL) == "False"


def broker_verdict(host: Host, image: str, marker: str) -> BrokerVerdict:
    # RabbitMQ does not guarantee downgrades: an image other than current's that opened the broker
    # data in this maintenance, or runs on it now, keeps the previous release off.
    if recorded_other_image(host, image, marker):
        return BrokerVerdict.OTHER_IMAGE
    containers = broker_containers(host)
    if not containers:
        return BrokerVerdict.NO_SERVICE_CONTAINER
    expected = capture(
        ["docker", "image", "inspect", "--format", "{{.Id}}", image], timeout=INSPECTION_TIMEOUT
    ).strip()
    if any(container["Image"] != expected for container in containers):
        return BrokerVerdict.OTHER_IMAGE
    if not any(broker_service(container) for container in containers):
        return BrokerVerdict.NO_SERVICE_CONTAINER
    return BrokerVerdict.UNCHANGED


def broker_evidence(host: Host, image: str, marker: str) -> BrokerEvidence:
    try:
        return BrokerEvidence(broker_verdict(host, image, marker))
    except UNREADABLE_EVIDENCE as error:
        return BrokerEvidence(BrokerVerdict.UNREADABLE, str(error))


def current_broker_evidence(host: Host) -> BrokerEvidence:
    try:
        image = broker_image(deployment_configuration(host.release))
        marker = file_sha256(host.marker)
    except UNREADABLE_EVIDENCE as error:
        return BrokerEvidence(BrokerVerdict.UNREADABLE, str(error))
    return broker_evidence(host, image, marker)


@dataclasses.dataclass(frozen=True)
class HelperStep:
    arguments: str


@dataclasses.dataclass(frozen=True)
class NoHelperStep:
    text: str


type NextStep = HelperStep | NoHelperStep


def current_moved(host: Host, session: Session) -> bool:
    return session.release != host.release_name


def evidence_step(host: Host, broker: BrokerEvidence) -> NoHelperStep | None:
    # The steps the broker evidence decides alone, whatever the session holds.
    match broker.verdict:
        case BrokerVerdict.UNREADABLE:
            return NoHelperStep(
                "Which broker images opened the broker data in this maintenance cannot be read "
                f"({broker.detail}); run neither abort nor restore until {broker_path(host)} and "
                "the rabbitmq container are checked."
            )
        case BrokerVerdict.NO_SERVICE_CONTAINER:
            return NoHelperStep(
                f"No rabbitmq service container of the release in {host.release} is listed (a "
                "one-off does not count), so which image last opened the broker data cannot be "
                "shown; run neither abort nor restore until the rabbitmq containers and "
                f"{broker_path(host)} are checked."
            )
    return None


def broker_step(host: Host, session: Session | None, broker: BrokerEvidence) -> NoHelperStep | None:
    """None when current's broker may start on the broker data."""
    if broker.verdict is BrokerVerdict.OTHER_IMAGE:
        if session is not None and session.restoring:
            return NoHelperStep(
                "An interrupted restore holds this maintenance, so no release is accepted, and a "
                "broker image other than the previous release's may have opened the broker data "
                "or has a rabbitmq container; RabbitMQ does not guarantee downgrades: run neither "
                f"abort nor restore until the rabbitmq containers and {broker_path(host)} are "
                "checked."
            )
        return NoHelperStep(RELEASE_FORWARD)
    return evidence_step(host, broker)


def require_current_broker(host: Host, session: Session | None) -> None:
    step = broker_step(host, session, current_broker_evidence(host))
    if step is not None:
        raise RefusedError(step.text)


def next_step(host: Host, session: Session | None, broker: BrokerEvidence) -> NextStep:
    step = broker_step(host, session, broker)
    if step is not None:
        return step
    if session is not None and current_moved(host, session):
        return NoHelperStep(
            f"The release in {host.release} is not {session.release}, which served "
            f"{session.object}: run neither abort nor restore. Follow 'A release that fails "
            "during maintenance' in the deployment guide."
        )
    if session is not None and session.database_changed:
        return HelperStep(f"restore --confirm {session.object}")
    return HelperStep("abort")


def next_step_text(host: Host, session: Session | None, helper: Callable[[str], str]) -> str:
    # The step under the broker evidence read now; helper frames the command of a helper step.
    step = next_step(host, session, current_broker_evidence(host))
    if isinstance(step, HelperStep):
        return helper(host.command(step.arguments))
    return step.text


def require_session_release(host: Host, session: Session, consequence: str) -> None:
    # The session's archive holds what its release served; no other release can serve it.
    if current_moved(host, session):
        step = next_step_text(host, session, lambda command: f"Run {command}.")
        raise RefusedError(f"{consequence} {step}")


def marker_identity(host: Host) -> str:
    identity = host.marker.read_text().strip()
    if not identity:
        identity = uuid.uuid4().hex
        write_synced(host.marker, identity)
    return identity


def status_command(host: Host) -> list[str]:
    command = [*compose(host), "ps", "--services"]
    for status in ("running", "restarting", "paused"):
        command += ["--status", status]
    return command


def running_services(host: Host) -> set[str]:
    return set(capture(status_command(host)).split())


def stop_group(host: Host, timeout: str, services: tuple[str, ...]) -> None:
    subprocess.run(
        [*compose(host), "stop", "-t", timeout, *services],
        check=True,
        timeout=int(timeout) + 60,
    )


def stop_in_order(host: Host) -> None:
    for timeout, services in STOP_ORDER:
        step(f"Stopping {', '.join(services)}")
        stop_group(host, timeout, services)


def stop_application(host: Host) -> None:
    stop_in_order(host)
    running = running_services(host) & APPLICATION_SERVICES
    if running:
        raise RuntimeError(f"Application containers still run: {', '.join(sorted(running))}.")


def require_maintenance(host: Host) -> None:
    if not host.marker.exists():
        raise RefusedError(f"{host.marker} does not exist; this step runs only during maintenance.")
    running = running_services(host) & APPLICATION_SERVICES
    if running:
        raise RefusedError(
            f"Application containers still run: {', '.join(sorted(running))}. "
            "This step runs only while the application is stopped."
        )


def write_runtime_secrets(host: Host) -> None:
    step(f"Writing the runtime secrets with {host.release}/deploy/runtime_secrets.py")
    subprocess.run(
        [sys.executable, str(host.release / "deploy/runtime_secrets.py"), str(host.config)],
        check=True,
    )


def start_support(host: Host) -> None:
    subprocess.run(
        [*compose(host), "up", "--detach", "--wait", "--wait-timeout", "180", *SUPPORT_SERVICES],
        check=True,
        timeout=240,
    )


def require_roles(host: Host) -> None:
    present = psql(
        host,
        "postgres",
        "-At",
        "-c",
        "SELECT count(*) FROM pg_roles WHERE rolname IN ('pyracast_owner', 'pyracast_app')",
    )
    if present.strip() != "2":
        raise RefusedError("The roles pyracast_owner and pyracast_app do not both exist.")


def dump_database(host: Host) -> tuple[str, Path]:
    stamp = datetime.datetime.now(datetime.UTC).strftime("%Y/%m/%d/%Y%m%dT%H%M%SZ")
    name = f"postgres/{stamp}{PRERESET}{uuid.uuid4().hex}.dump"
    archive = archive_path(host, name)
    unfinished = archive.with_suffix(".partial")
    with unfinished.open("wb") as stream:
        subprocess.run(
            [
                *compose(host),
                "exec",
                "-T",
                "postgres",
                "pg_dump",
                "-U",
                "postgres",
                "-d",
                "pyracast",
                "--format=custom",
                "--compress=zstd:3",
            ],
            stdout=stream,
            check=True,
            timeout=1200,
        )
    unfinished.replace(archive)
    return name, archive


def wait_until_ready(container: str) -> None:
    probe = ["docker", "exec", container, "pg_isready", "-h", "127.0.0.1", "-U", "postgres"]
    for _attempt in range(60):
        if subprocess.run([*probe, "-d", "pyracast"], capture_output=True).returncode == 0:
            return
        time.sleep(1)
    raise RuntimeError("The throwaway PostgreSQL did not become ready.")


@contextmanager
def throwaway_database(host: Host, archive: Path) -> Iterator[str]:
    """The name of a container whose database pyracast is archive's copy, owned by postgres."""
    configuration = json.loads(capture([*compose(host), "config", "--format", "json"]))
    image = configuration["services"]["postgres"]["image"]
    container = "pyracast-reset-" + uuid.uuid4().hex
    volume = container + "-data"
    connection = ["-h", "127.0.0.1", "-U", "postgres", "-d", "pyracast"]
    try:
        subprocess.run(["docker", "volume", "create", volume], check=True, capture_output=True)
        subprocess.run(
            [
                "docker",
                "run",
                "--detach",
                "--name",
                container,
                "--network",
                "none",
                "--memory",
                "768m",
                "--pids-limit",
                "100",
                "--security-opt",
                "no-new-privileges:true",
                "--env",
                "POSTGRES_HOST_AUTH_METHOD=trust",
                "--env",
                "POSTGRES_DB=pyracast",
                "--volume",
                f"{volume}:/var/lib/postgresql",
                image,
            ],
            check=True,
            capture_output=True,
        )
        wait_until_ready(container)
        with archive.open("rb") as stream:
            subprocess.run(
                [
                    "docker",
                    "exec",
                    "-i",
                    container,
                    "pg_restore",
                    *connection,
                    "--exit-on-error",
                    "--single-transaction",
                    "--no-owner",
                    "--no-acl",
                ],
                stdin=stream,
                check=True,
                capture_output=True,
                timeout=1200,
            )
        yield container
    finally:
        subprocess.run(["docker", "rm", "--force", container], capture_output=True, check=False)
        subprocess.run(["docker", "volume", "rm", volume], capture_output=True, check=False)


@contextmanager
def throwaway_copy(host: Host, archive: Path) -> Iterator[Callable[[str], str]]:
    with throwaway_database(host, archive) as container:
        query = ["docker", "exec", container, "psql", "-X", "-v", "ON_ERROR_STOP=1"]
        connection = ["-h", "127.0.0.1", "-U", "postgres", "-d", "pyracast"]
        yield lambda sql: capture([*query, *connection, "-At", "-c", sql])


def verify_archive(host: Host, archive: Path) -> dict[str, int]:
    with throwaway_copy(host, archive) as query:
        return parse_counts(query(COUNT_SQL))


def export_name(archive: str) -> str:
    return archive.removesuffix(".dump") + ".solcast.jsonl.gz"


def exported_rows(path: Path, counted: int) -> int:
    rows = 0
    try:
        # A zero-byte file reads as an empty gzip stream.
        if path.stat().st_size == 0:
            raise ValueError("the file holds no gzip member")
        with gzip.open(path, "rb") as lines:
            for line in lines:
                if not isinstance(json.loads(line), dict):
                    raise ValueError("a line is not a JSON object")
                rows += 1
    except (OSError, EOFError, ValueError, zlib.error) as error:
        raise RuntimeError(f"{path} is not gzip-compressed JSON lines: {error}") from error
    if rows != counted:
        raise RuntimeError(
            f"The Solcast export holds {rows} snapshots; the database counts {counted}."
        )
    return rows


def export_solcast(host: Host, archive: str) -> SolcastExport:
    name = export_name(archive)
    packed = archive_path(host, name)
    lines = packed.with_suffix("")
    step("Exporting the Solcast snapshots")
    with lines.open("wb") as stream:
        subprocess.run(
            [
                *compose(host),
                "exec",
                "-T",
                "--env",
                "PGTZ=UTC",
                "postgres",
                "psql",
                "-X",
                "-v",
                "ON_ERROR_STOP=1",
                "-U",
                "postgres",
                "-d",
                "pyracast",
                "-c",
                SOLCAST_EXPORT_SQL,
            ],
            stdout=stream,
            check=True,
            timeout=1200,
        )
    subprocess.run(["gzip", "--force", str(lines)], check=True, timeout=1200)
    counted = int(psql(host, "pyracast", "-At", "-c", SOLCAST_COUNT_SQL))
    rows = exported_rows(packed, counted)
    step(f"Uploading gs://{host.bucket}/{name}")
    upload_backup(host.bucket, name, packed)
    return SolcastExport(object=name, sha256=file_sha256(packed), rows=rows)


def download_archive(host: Host, name: str) -> Path:
    path = f"{host.bucket}/o/{quote(name, safe='')}"
    headers = {"Authorization": f"Bearer {access_token()}"}
    described = urllib.request.Request(
        f"https://storage.googleapis.com/storage/v1/b/{path}", headers=headers
    )
    with urllib.request.urlopen(described, timeout=30) as reply:  # noqa: S310
        metadata = json.load(reply)
    archive = archive_path(host, name)
    unfinished = archive.with_suffix(".partial")
    media = urllib.request.Request(
        f"https://storage.googleapis.com/storage/v1/b/{path}?alt=media", headers=headers
    )
    with urllib.request.urlopen(media, timeout=300) as reply, unfinished.open("wb") as stream:  # noqa: S310
        while block := reply.read(1024 * 1024):
            stream.write(block)
    with unfinished.open("rb") as stream:
        md5 = base64.b64encode(hashlib.file_digest(stream, "md5").digest()).decode()
    if (
        not isinstance(metadata, dict)
        or metadata.get("md5Hash") != md5
        or metadata.get("size") != str(unfinished.stat().st_size)
    ):
        unfinished.unlink()
        raise RefusedError(f"The download of {name} does not match the bucket's checksum.")
    unfinished.replace(archive)
    return archive


def fetch_export(host: Host, archive: str, counted: int) -> SolcastExport:
    name = export_name(archive)
    step(f"Downloading gs://{host.bucket}/{name}")
    path = download_archive(host, name)
    rows = exported_rows(path, counted)
    return SolcastExport(object=name, sha256=file_sha256(path), rows=rows)


def fetch_record(host: Host, name: str) -> None:
    step(f"Downloading gs://{host.bucket}/{name}")
    archive = download_archive(host, name)
    step("Restoring it into a throwaway PostgreSQL")
    with throwaway_copy(host, archive) as query:
        counts = parse_counts(query(COUNT_SQL))
        snapshots = int(query(SOLCAST_COUNT_SQL)) if PRERESET in name else None
    solcast = None if snapshots is None else fetch_export(host, name, snapshots)
    record = Record(object=name, sha256=file_sha256(archive), counts=counts, solcast=solcast)
    save_record(host, record)


def queue_messages(host: Host) -> dict[str, int]:
    output = capture(
        [
            *compose(host),
            "exec",
            "-T",
            "rabbitmq",
            "rabbitmqctl",
            "list_queues",
            "--quiet",
            "--no-table-headers",
            "name",
            "messages",
        ]
    )
    rows = (line.split("\t") for line in output.splitlines() if line.strip())
    return {name: int(count) for name, count in rows}


def purge_queues(host: Host) -> None:
    # New primary keys restart at 1, so a leftover message would address an unrelated row.
    queues = sorted(queue_messages(host))
    for name in queues:
        capture([*compose(host), "exec", "-T", "rabbitmq", "rabbitmqctl", "purge_queue", name])
    remaining = {name: count for name, count in queue_messages(host).items() if count}
    if remaining:
        listed = ", ".join(f"{name}: {count}" for name, count in sorted(remaining.items()))
        raise RuntimeError(f"Queues still hold messages after the purge ({listed}).")
    step(f"Purged {len(queues)} queues: {', '.join(queues)}")


def recreate_database(host: Host) -> None:
    step("Dropping and recreating database pyracast")
    psql(
        host,
        "postgres",
        "-c",
        "DROP DATABASE IF EXISTS pyracast WITH (FORCE)",
        "-c",
        "CREATE DATABASE pyracast",
    )
    provision(host)


def provision(host: Host) -> None:
    step("Applying deploy/bootstrap.sql")
    bootstrap = (host.release / "deploy/bootstrap.sql").read_text()
    psql(host, "pyracast", "--single-transaction", script=bootstrap)


def check_roles(host: Host) -> None:
    step("Checking the owner and runtime roles")
    psql(host, "pyracast", script=ROLE_CHECK_SQL)
    subprocess.run(
        [*compose(host), "run", "--rm", "--no-deps", "api", "python", "-c", CONNECT_CHECK],
        check=True,
        capture_output=True,
        text=True,
        timeout=300,
    )


def restore_live(host: Host, archive: Path) -> None:
    step(f"Restoring {archive.name} with owners and privileges")
    with archive.open("rb") as stream:
        subprocess.run(
            [
                *compose(host),
                "exec",
                "-T",
                "postgres",
                "pg_restore",
                "-U",
                "postgres",
                "-d",
                "pyracast",
                "--exit-on-error",
                "--single-transaction",
            ],
            stdin=stream,
            check=True,
            capture_output=True,
            timeout=1200,
        )


def migrations_applied(api: list[str]) -> bool:
    result = subprocess.run(
        [*api, "pyracast", "migrate", "--check"],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    if result.returncode != 0 and result.stderr:
        print_safely(result.stderr.strip(), error=True)
    return result.returncode == 0


def release_serves(host: Host) -> bool:
    step(f"Checking that the release in {host.release} has every migration it needs applied")
    return migrations_applied([*compose(host), "run", "--rm", "--no-deps", "api"])


def release_serves_archive(host: Host, archive: Path) -> bool:
    step(f"Checking that the release in {host.release} serves a throwaway copy of {archive.name}")
    with (
        tempfile.TemporaryDirectory(prefix="pyracast-reset-") as directory,
        throwaway_database(host, archive) as container,
    ):
        override = Path(directory) / "throwaway.yaml"
        override.write_text(THROWAWAY_CLIENT.format(container=container))
        probe = f"{container}-probe"
        run = ["-f", str(override), "run", "--rm", "--no-deps", "--name", probe]
        try:
            return migrations_applied([*compose(host), *run, "--env", "PGUSER=postgres", "api"])
        finally:
            subprocess.run(["docker", "rm", "--force", probe], capture_output=True, check=False)


def start_release(host: Host) -> None:
    step(f"Starting the release in {host.release}")
    identity = host.marker.read_text()
    mark_served(host)
    try:
        subprocess.run(
            [*compose(host), "up", "--detach", "--wait", "--wait-timeout", "180"],
            check=True,
            timeout=300,
        )
        if not site_ready(host, attempts=18):
            raise RuntimeError("The release started, but /health/ready/ did not answer ok.")
        host.marker.unlink()
        sync(host.marker.parent)
        subprocess.run(["systemctl", "reset-failed", "pyracast.service"], check=True)
        subprocess.run(["systemctl", "start", "pyracast.service"], check=True)
    except BaseException as failure:
        raise stop_after_failed_start(host, identity, failure) from failure


def attempt[T](
    problems: list[tuple[str, BaseException]], what: str, action: Callable[[], T]
) -> T | None:
    try:
        return action()
    except BaseException as error:  # Ctrl-C included: every cleanup step still runs.
        problems.append((what, error))
        return None


def marker_state(host: Host, identity: str) -> MarkerState:
    try:
        content = host.marker.read_text()
    except FileNotFoundError:
        return "missing"
    return "held" if content.strip() == identity.strip() else "foreign"


def defer_signals(received: list[str]) -> dict[signal.Signals, SignalHandler]:
    def record(number: int, _frame: FrameType | None) -> None:
        received.append(signal.Signals(number).name)

    # Main thread only. Python's raising Ctrl-C default could skip a cleanup step or lose the
    # report, so the handlers stay deferred until main has printed it and calls restore_signals.
    return {number: signal.signal(number, record) for number in (signal.SIGINT, signal.SIGTERM)}


def restore_signals(handlers: dict[signal.Signals, SignalHandler], received: list[str]) -> None:
    try:
        signal.signal(signal.SIGTERM, handlers[signal.SIGTERM])
    finally:
        try:
            signal.signal(signal.SIGINT, handlers[signal.SIGINT])
        except KeyboardInterrupt:
            received.append("SIGINT")


def stop_after_failed_start(host: Host, identity: str, failure: BaseException) -> StartFailedError:
    received: list[str] = []
    handlers = defer_signals(received)
    cleanup_step("Writing the maintenance marker back and stopping the application again")
    problems: list[tuple[str, BaseException]] = []
    attempt(
        problems, "Writing the maintenance marker back", lambda: write_synced(host.marker, identity)
    )
    for timeout, services in STOP_ORDER:
        names = ", ".join(services)
        cleanup_step(f"Stopping {names}")
        attempt(problems, f"Stopping {names}", partial(stop_group, host, timeout, services))
    running = attempt(
        problems,
        "Listing the running containers",
        lambda: running_services(host) & APPLICATION_SERVICES,
    )
    marker = attempt(
        problems, "Reading the maintenance marker", lambda: marker_state(host, identity)
    )
    return StartFailedError(
        failure, problems, identity, marker or "unknown", running, received, handlers
    )


def end_session(host: Host) -> None:
    host.session.unlink(missing_ok=True)


def print_prepared(host: Host, record: Record, solcast: SolcastExport) -> None:
    print("\nPre-reset archive verified: the restored copy has every table's live row count.")
    print(f"  Object:  gs://{host.bucket}/{record.object}")
    print(f"  SHA-256: {record.sha256}")
    print(f"  Archive: {archive_path(host, record.object)}")
    print(f"  Solcast export: gs://{host.bucket}/{solcast.object}")
    print(f"  Solcast SHA-256: {solcast.sha256}")
    print(f"  Solcast snapshots: {solcast.rows}")
    # install-release.sh names a release directory <commit>-<image digest prefix>.
    print(f"  Release commit: {host.release_name.partition('-')[0]}")
    for key, value in sorted(release_values(host).items()):
        if key.endswith("_IMAGE"):
            print(f"  {key}={value}")
    print(f"  Runtime secret version: {host.runtime_version}")
    print(f"  Tables: {len(record.counts)}, rows: {sum(record.counts.values())}")
    for table, count in sorted(record.counts.items()):
        print(f"    {table} {count}")
    kept = archive_path(host, record.object).name
    earlier = sorted(path.name for path in host.state.glob("*.dump") if path.name != kept)
    if earlier:
        print(f"Earlier archives in {host.state}: {', '.join(earlier)}.")
        print(
            "Delete each with its .json record and Solcast export once their off-host copies "
            "are verified."
        )
    print("The site is down. Copy the archive and the Solcast export off the host, then run:")
    print(f"  {host.command(f'reset --confirm {record.object}')}")
    print("To serve the previous release again instead, run:")
    print(f"  {host.command('abort')}")


def prepare(host: Host) -> None:
    with database_locks(host):
        if host.marker.exists():
            recovery = next_step_text(
                host,
                current_session(host),
                lambda command: (
                    f"After an interrupted prepare run {command}; after a failed release follow "
                    "'A release that fails during maintenance' in the deployment guide."
                ),
            )
            raise RefusedError(f"{host.marker} exists: the site is in maintenance. {recovery}")
        if not site_ready(host, attempts=0):
            raise RefusedError("The site does not answer /health/ready/ with ok.")
        withdraw_release_run(host)
        host.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        step(f"Blocking automatic starts with {host.marker}")
        identity = uuid.uuid4().hex
        write_synced(host.marker, identity)
        stop_application(host)
        step("Dumping database pyracast")
        name, archive = dump_database(host)
        digest = file_sha256(archive)
        step(f"Uploading gs://{host.bucket}/{name}")
        upload_backup(host.bucket, name, archive)
        live = table_counts(host)
        step("Restoring the archive into a throwaway PostgreSQL")
        require_equal_counts(live, verify_archive(host, archive), "Live and restored")
        solcast = export_solcast(host, name)
        record = Record(object=name, sha256=digest, counts=live, solcast=solcast)
        save_record(host, record)
        save_session(
            host,
            Session(
                marker=identity,
                object=name,
                release=host.release_name,
                replaced=False,
                quiet_since_dump=True,
            ),
        )
    print_prepared(host, record, solcast)


def require_unchanged_database(host: Host) -> None:
    if not host.marker.exists():
        raise RefusedError(f"{host.marker} does not exist; abort runs only during maintenance.")
    session = current_session(host)
    if session is not None and session.database_changed:
        raise RefusedError(
            "the database changed in this maintenance; starting the previous release now "
            "would serve it without the data it served. "
            + next_step_text(host, session, lambda command: f"Run {command}")
        )


def start_support_of_current(host: Host) -> None:
    write_runtime_secrets(host)
    start_support(host)


def serve_current_release(host: Host) -> None:
    """The caller holds the release lock."""
    if not release_serves(host):
        raise RefusedError(
            f"The release in {host.release} cannot serve database pyracast: migrate --check "
            "reports unapplied migrations. Bring the data back with restore --confirm OBJECT "
            "(see 'A release that fails during maintenance' in the deployment guide)."
        )
    start_release(host)
    end_session(host)


def abort(host: Host) -> None:
    with release_lock(host):
        require_unchanged_database(host)
        require_current_broker(host, current_session(host))
        withdraw_release_run(host)
        start_support_of_current(host)
        serve_current_release(host)
    print("The previous release serves again and the marker is removed. Nothing else to do.")


def reset(host: Host, name: str) -> None:
    require_object_name(name)
    with database_locks(host):
        require_maintenance(host)
        session = current_session(host)
        if session is None or session.object != name or PRERESET not in name or session.restoring:
            raise RefusedError(
                f"{name} is not the pre-reset archive that prepare verified in this maintenance, "
                "or a restore holds it. Run prepare first and confirm the object it printed."
            )
        require_session_release(
            host,
            session,
            f"a reset now would erase what the release in {host.release} has served since.",
        )
        require_current_broker(host, session)
        withdraw_release_run(host)
        verified_record(host, name)
        write_runtime_secrets(host)
        start_support(host)
        require_roles(host)
        purge_queues(host)
        save_session(host, dataclasses.replace(session, replaced=True))
        recreate_database(host)
        check_roles(host)
    print("\nDatabase pyracast is empty, provisioned and reachable by both roles.")
    print(f"The marker {host.marker} stays: the site is down until the next release.")
    print("Next: redeploy main. In GitHub, Actions, run CI on main, which rebuilds its images.")
    print("The marker holds back its automatic Release; once that ends, run Release on main.")
    print("If that release fails, follow 'A release that fails during maintenance' in the")
    print("deployment guide. Only if its advice names this command, bring the data back with:")
    print(f"  {host.command(f'restore --confirm {name}')}")


def claim_restore(host: Host, session: Session | None, name: str) -> Session:
    """Takes the maintenance for this restore. Only the session's own object keeps evidence that
    nothing served after its dump; a re-run reads its own claim and so keeps the decision."""
    quiet = session is not None and session.object == name and session.quiet_since_dump is True
    claim = Session(
        marker=marker_identity(host),
        object=name,
        release=host.release_name,
        replaced=True,
        restoring=True,
        quiet_since_dump=quiet,
    )
    save_session(host, claim)
    return claim


def mark_served(host: Host) -> None:
    """Before anything serves under a session, its dump stops being evidence of a quiet database."""
    session = current_session(host)
    if session is not None and session.quiet_since_dump is not False:
        save_session(host, dataclasses.replace(session, quiet_since_dump=False))


HOLD_COMMAND = ("pyracast", "hold_after_restore", "--archive")


def hold_background_work(host: Host, name: str) -> str:
    """Holds mail and scheduled work in the restored database before any process starts; the
    printed hold names the recovery id the operator lifts it with."""
    step("Holding mail and scheduled work until a person lifts the hold")
    result = subprocess.run(
        [*compose(host), "run", "--rm", "--no-deps", "api", *HOLD_COMMAND, name],
        check=True,
        capture_output=True,
        text=True,
        timeout=300,
    )
    return result.stdout.strip()


def restore(host: Host, name: str) -> None:
    require_object_name(name)
    with database_locks(host):
        require_maintenance(host)
        session = current_session(host)
        if session is not None and session.database_changed and session.object != name:
            raise RefusedError(
                f"the database changed in this maintenance; only {session.object} holds the data "
                "the previous release served. "
                + next_step_text(host, session, lambda command: f"Run {command}")
            )
        if session is not None:
            require_session_release(
                host,
                session,
                f"a restore now would start the release in {host.release} on data it did not "
                "serve.",
            )
        require_current_broker(host, session)
        withdraw_release_run(host)
        host.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_runtime_secrets(host)
        if load_record(host, name) is None:
            fetch_record(host, name)
        record, archive = verified_record(host, name)
        if not record.counts.get("django_migrations"):
            raise RefusedError(
                f"{name} holds no applied migration, so no release can serve it. Name the archive "
                "prepare printed, or the pre-release dump of a release that failed without a reset."
            )
        if not release_serves_archive(host, archive):
            raise RefusedError(
                f"The release in {host.release} cannot serve {name}: migrate --check on a "
                "throwaway copy did not find its migrations applied. Name an archive that this "
                "release wrote."
            )
        # The claim precedes every change: neither the host nor a release takes this maintenance.
        claim = claim_restore(host, session, name)
        start_support(host)
        require_roles(host)
        purge_queues(host)
        recreate_database(host)
        restore_live(host, archive)
        provision(host)
        require_equal_counts(record.counts, table_counts(host), "Archived and restored")
        check_roles(host)
        held = None if claim.quiet_since_dump else hold_background_work(host, name)
        start_release(host)
        end_session(host)
    print(f"\n{name} is restored and the previous release serves again; the marker is removed.")
    if held is not None:
        print(
            f"{held}\nMail and scheduled work are held and every session has ended. "
            "Lift the hold as 'Restore a backup' in the deployment guide says."
        )


RECOVERY = {
    "prepare": "The marker exists and the site is down: run {abort} to serve the previous release "
    "again, then run prepare again.",
    "abort": "The marker stays and the site is down. Inspect the containers and run {abort} again.",
    "reset": "The marker stays and the site is down. Every step repeats safely: run the same reset "
    "command again, or bring the data back with {restore}.",
    "restore": "The marker stays and the site is down. Every step repeats safely from the verified "
    "archive: run {restore} again.",
}


def print_recovery(host: Host, options: argparse.Namespace) -> None:
    confirm = getattr(options, "confirm", "OBJECT")
    print(
        RECOVERY[options.command].format(
            abort=host.command("abort"), restore=host.command(f"restore --confirm {confirm}")
        ),
        file=sys.stderr,
    )


def stop_outcome(problem: BaseException | None) -> str:
    if problem is None:
        return "done"
    return "interrupted" if isinstance(problem, KeyboardInterrupt) else "failed"


def print_failed_start(host: Host, what: str, rerun: str, error: StartFailedError) -> None:
    shown = shlex.quote(error.identity.strip())
    lines = [outcome(what, error.failure)]
    lines += [outcome(what, problem) for what, problem in error.problems]
    lines += [
        f"{name} arrived after the start failed; every cleanup step was still attempted."
        for name in dict.fromkeys(error.signals)
    ]
    failed = dict(error.problems)
    stops = [
        f"{names} {stop_outcome(failed.get(f'Stopping {names}'))}"
        for names in (", ".join(services) for _, services in STOP_ORDER)
    ]
    lines.append("Stop commands in the installer's order: " + "; ".join(stops) + ".")
    lines.append(MARKER_REPORT[error.marker].format(marker=host.marker, identity=shown))
    steps = []
    if error.running is None:
        lines.append("Whether application containers run is unknown.")
        status = " ".join(status_command(host))
        steps.append(f"make sure {status} lists no application service")
    elif error.running:
        names = sorted(error.running)
        lines.append(f"Application containers still run: {', '.join(names)}.")
        steps.append(f"stop them with {' '.join(compose(host))} stop -t 660 {' '.join(names)}")
    else:
        lines.append("No application container runs: the site is down.")
    if error.marker != "held":
        steps.append(f"write the identity back with printf %s {shown} > {host.marker} && sync")
    steps.append(f"run {rerun} again")
    lines.append("Next: " + "; then ".join(steps) + ".")
    print_safely("\n".join(lines), error=True)


def release_broken_streams() -> None:
    # CPython exits with 120 instead of main's status when it cannot flush stdout or stderr at exit.
    for stream in (sys.stdout, sys.stderr):
        with suppress(ValueError):  # closed, which the exit skips, or not backed by a descriptor
            try:
                stream.flush()
            except OSError:
                descriptor = stream.fileno()
                devnull = os.open(os.devnull, os.O_WRONLY)
                os.dup2(devnull, descriptor)
                os.close(devnull)


def main(arguments: list[str] | None = None) -> int:
    try:
        return command_line(arguments)
    finally:
        release_broken_streams()


def command_line(arguments: list[str] | None) -> int:
    parser = argparse.ArgumentParser(
        description="Reset or restore the production database during a planned maintenance."
    )
    parser.add_argument("host_config", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("prepare", help="stop the site and keep a verified pre-reset archive")
    commands.add_parser("abort", help="start the previous release again")
    for name, text in (
        ("reset", "purge the queues and recreate an empty database"),
        ("restore", "bring the database back from a verified archive and start the release"),
    ):
        commands.add_parser(name, help=text).add_argument(
            "--confirm", metavar="OBJECT", required=True
        )
    options = parser.parse_args(arguments)
    try:
        host = load_host(options.host_config)
    except (OSError, ValueError, KeyError) as error:
        print(
            f"Cannot read the host configuration {options.host_config}: {error!r}", file=sys.stderr
        )
        return 2
    try:
        match options.command:
            case "prepare":
                prepare(host)
            case "abort":
                abort(host)
            case "reset":
                reset(host, options.confirm)
            case _:
                restore(host, options.confirm)
    except RefusedError as error:
        print(f"Refused: {error} No data was changed.", file=sys.stderr)
        return 2
    except StartFailedError as error:
        rerun = "abort" if options.command == "abort" else f"restore --confirm {options.confirm}"
        try:
            print_failed_start(host, options.command, host.command(rerun), error)
        finally:
            restore_signals(error.handlers, error.signals)
        return 130 if error.interrupted else 1
    except KeyboardInterrupt:
        print(f"{options.command} was interrupted.", file=sys.stderr)
        print_recovery(host, options)
        return 130
    except Exception as error:
        print(outcome(options.command, error), file=sys.stderr)
        print_recovery(host, options)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
