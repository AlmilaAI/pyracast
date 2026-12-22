import ast
import contextlib
import dataclasses
import functools
import gzip
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
import yaml

from deploy import release_record, reset_database
from deploy.reset_database import BrokerEvidence, BrokerVerdict
from tests.support.reset_host import (
    BROKER_CASES,
    FakeCommands,
    arrange_broker,
    broker_step,
)

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
# The helper that recovers the first upgrade to this installer: deploy/reset_database.py on main
# at 7c7c272. Its application services are every service of its drain order.
FIRST_UPGRADE = "7c7c272"
# The helper of the release production serves when this one is installed: main at 4d94243c.
PREVIOUS_RELEASE = "4d94243c"
# The released helper that recovers the first release carrying the restore hold; the hosted Python
# job fetches this one revision, so its control never skips.
RELEASED_MAIN = "c6d7f69b8148880c71afe63e0102724ceca50ca6"
FIRST_UPGRADE_STOP_ORDER = (
    ("660", ("dispatcher",)),
    ("660", ("worker", "notifications")),
    ("100", ("gateway", "api", "web")),
)
FIRST_UPGRADE_HELPER_FILES = (
    "__init__.py",
    "reset_database.py",
    "backup.py",
    "host.py",
    "operations_log.py",
    "release_record.py",
)
ARCHIVE = "postgres/2026/11/18/20261118T090000Z-prereset-0123456789abcdef.dump"
# The maintenance's current, /opt/pyracast/current, names the release directory "current" here.
REPLACED = {"marker": "m", "object": ARCHIVE, "release": "current", "replaced": True}
# The release directory the installer promotes in this maintenance.
TARGET = "d" * 40 + "-0123456789ab"
OTHER_TARGET = "e" * 40 + "-0123456789ab"
# The release a prepared archive was dumped from, other than the one current names.
PREPARED_UNDER = "f" * 40 + "-0123456789ab"
UNCHANGED = BrokerEvidence(BrokerVerdict.UNCHANGED)
# Table counts of a database whose ledger the previous release serves ("current"), one that names
# migrations of a newer release ("newer") and a recreated, empty one.
COUNTS = {
    "current": "django_migrations 40\nplants_plant 3",
    "newer": "django_migrations 41\nplants_plant 3",
    "empty": "",
}
# Runs one command through a helper's own argument parsing, guards and steps against a model of
# the database: the database and every archive hold one of COUNTS' states, and the previous
# release's migrate --check passes only on "current". Exit status 0 with "served" written means
# the previous release serves again.
MODEL = """
import contextlib, dataclasses, json, sys
from pathlib import Path
root, state, running, *arguments = sys.argv[1:]
sys.path.insert(0, root)
from deploy import reset_database as helper
state = Path(state)
database = state / "database.json"
counts = json.loads((state / "counts.json").read_text())

def ledger():
    return json.loads(database.read_text())

def load(value):
    database.write_text(json.dumps(value))

def archived(archive):
    return json.loads(archive.read_text())

@contextlib.contextmanager
def throwaway_copy(host, archive):
    yield lambda sql: counts[archived(archive)]

def download_archive(host, name):
    archive = helper.archive_path(host, name)
    archive.write_bytes((state / "bucket" / name).read_bytes())
    return archive

def start_release(host):
    (state / "served").write_text(ledger())
    host.marker.unlink()

loaded = helper.load_host
helper.load_host = lambda config: dataclasses.replace(
    loaded(config), marker=state / "release-blocked", state=state / "reset"
)
helper.release_lock = lambda host: contextlib.nullcontext()
helper.database_locks = helper.release_lock
helper.running_services = lambda host: set(json.loads(running))
helper.sync = lambda path: None
for name in (
    "write_runtime_secrets", "start_support", "require_roles", "purge_queues", "provision",
    "check_roles",
):
    setattr(helper, name, lambda host: None)
helper.download_archive = download_archive
helper.throwaway_copy = throwaway_copy
helper.recreate_database = lambda host: load("empty")
helper.restore_live = lambda host, archive: load(archived(archive))
helper.table_counts = lambda host: helper.parse_counts(counts[ledger()])
helper.release_serves = lambda host: ledger() == "current"
helper.release_serves_archive = lambda host, archive: archived(archive) == "current"
helper.start_release = start_release

def capture(command, **options):
    # Current's broker image opened the broker data, and its service container runs it.
    if "config" in command:
        return json.dumps({"services": {"rabbitmq": {"image": "broker"}}})
    if command[:2] == ["docker", "inspect"]:
        labels = {"com.docker.compose.service": "rabbitmq", "com.docker.compose.oneoff": "False"}
        return json.dumps([{"Image": "id:broker", "Config": {"Labels": labels}}])
    if "ps" in command:
        return "broker\\n"
    return "id:broker\\n"

helper.capture = capture
sys.exit(helper.command_line(arguments))
"""
# Reads the session as a helper's own guards read it.
READ = """
import dataclasses, json, sys
from pathlib import Path
root, state = sys.argv[1:]
sys.path.insert(0, root)
from deploy import reset_database as helper
host = helper.Host(
    config=Path(state, "host.json"), release=Path(root), bucket="pyracast-backups",
    runtime_version="1", marker=Path(state, "release-blocked"), state=Path(state, "reset"),
)
print(json.dumps(dataclasses.asdict(helper.current_session(host))))
"""


def installer() -> str:
    return (DEPLOY / "install-release.sh").read_text(encoding="utf-8")


def function_body(name: str) -> str:
    script = installer()
    start = script.index(f"\n{name}() {{\n")
    return script[start : script.index("\n}\n", start) + 1]


def stop_path() -> str:
    return function_body("stop_application")


def stopped(lines: str) -> set[str]:
    return {
        service
        for match in re.finditer(
            r'"\$\{compose\[@\]\}" stop -t \d+ ([a-z ]+) \|\| stopped=0', lines
        )
        for service in match[1].split()
    }


def long_running_services() -> set[str]:
    services = yaml.safe_load((DEPLOY / "compose.yaml").read_text(encoding="utf-8"))["services"]
    return {name for name, service in services.items() if "profiles" not in service}


def left_running() -> dict[str, set[str]]:
    body = stop_path()
    branch = body.index("if (( notice == 1 )); then")
    otherwise = body.index("else", branch)
    end = body.index("fi\n", otherwise)
    common = stopped(body[:branch])
    return {
        "notice": long_running_services() - common - stopped(body[branch:otherwise]),
        "stopped": long_running_services() - common - stopped(body[otherwise:end]),
    }


def first_upgrade_application() -> frozenset[str]:
    return frozenset(service for _, group in FIRST_UPGRADE_STOP_ORDER for service in group)


def notice_check() -> str:
    match = re.search(r"python3 -I -c '([^']+)' /opt/pyracast/current", installer())
    assert match is not None
    return match[1]


def helper_keeps_notice(release: Path) -> bool:
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-c", notice_check(), str(release)],
        capture_output=True,
        check=False,
    )
    return result.returncode == 0


def main_source(name: str, commit: str = FIRST_UPGRADE) -> str | None:
    result = subprocess.run(  # noqa: S603
        ["git", "show", f"{commit}:deploy/{name}"],  # noqa: S607
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    return result.stdout if result.returncode == 0 else None


def helper_sources(commit: str) -> dict[str, str] | None:
    # Read from git, never vendored.
    sources = {name: main_source(name, commit) for name in FIRST_UPGRADE_HELPER_FILES}
    if any(source is None for source in sources.values()):
        return None
    return {name: str(source) for name, source in sources.items()}


def written_helper(root: Path, sources: dict[str, str]) -> Path:
    (root / "deploy").mkdir(parents=True)
    for name, source in sources.items():
        (root / "deploy" / name).write_text(source, encoding="utf-8")
    return root


def first_upgrade_helper(root: Path, commit: str = FIRST_UPGRADE) -> Path:
    sources = helper_sources(commit)
    if sources is None:
        pytest.skip(f"Needs the history of main at {commit}; CI checks out one commit.")
    return written_helper(root, sources)


def released_helper(root: Path) -> Path:
    sources = helper_sources(RELEASED_MAIN)
    if sources is None:
        pytest.fail(
            f"Fetch the released helper: git fetch --no-tags --depth=1 origin {RELEASED_MAIN}"
        )
    return written_helper(root, sources)


def helper_root(helper: str, tmp_path: Path) -> Path:
    if helper == "current":
        return ROOT
    commit = PREVIOUS_RELEASE if helper == "previous" else FIRST_UPGRADE
    return first_upgrade_helper(tmp_path / helper, commit)


class Maintenance:
    """A host during one maintenance, as the installer and the helper leave it."""

    def __init__(self, state: Path) -> None:
        state.mkdir()
        (state / "host.json").write_text(
            json.dumps({"backup_bucket": "pyracast-backups", "runtime_secret_version": "1"}),
            encoding="utf-8",
        )
        (state / "counts.json").write_text(json.dumps(COUNTS), encoding="utf-8")
        self.state = state
        self.host = reset_database.Host(
            config=Path("/etc/pyracast/host.json"),
            release=Path("/opt/pyracast/current"),
            bucket="pyracast-backups",
            runtime_version="1",
            marker=state / "release-blocked",
            state=state / "reset",
        )
        self.runs: list[str] = []
        self.load("current")

    def load(self, ledger: str) -> None:
        (self.state / "database.json").write_text(json.dumps(ledger), encoding="utf-8")

    def ledger(self) -> str:
        return str(json.loads((self.state / "database.json").read_text(encoding="utf-8")))

    def prepare(self, release: str = "current") -> None:
        identity = "prepared-identity"
        reset_database.write_synced(self.host.marker, identity)
        self.host.state.mkdir(exist_ok=True)
        archive = reset_database.archive_path(self.host, ARCHIVE)
        archive.write_text(json.dumps(self.ledger()), encoding="utf-8")
        export = reset_database.export_name(ARCHIVE)
        exported = reset_database.archive_path(self.host, export)
        exported.write_bytes(gzip.compress(b""))
        solcast = reset_database.SolcastExport(
            object=export, sha256=reset_database.file_sha256(exported), rows=0
        )
        record = reset_database.Record(
            object=ARCHIVE,
            sha256=reset_database.file_sha256(archive),
            counts=reset_database.parse_counts(COUNTS[self.ledger()]),
            solcast=solcast,
        )
        reset_database.save_record(self.host, record)
        session = reset_database.Session(
            marker=identity,
            object=ARCHIVE,
            release=release,
            replaced=False,
            quiet_since_dump=True,
        )
        reset_database.save_session(self.host, session)

    def reset(self) -> None:
        session = reset_database.current_session(self.host)
        assert session is not None
        reset_database.save_session(self.host, dataclasses.replace(session, replaced=True))
        self.load("empty")

    @property
    def record(self) -> Path:
        return self.state / "prerelease-backup.json"

    def release(self, *, migrates: bool) -> str:
        """One installer run: the marker, its pre-release dump and, before migrate, its record.

        backup.py uploads the dump and keeps it where the recovery helper looks for an archive.
        """
        if not self.host.marker.exists():
            self.host.marker.touch()
        name = f"postgres/2026/11/18/20261118T1{len(self.runs)}0000Z-prerelease-run.dump"
        dump = self.state / "bucket" / name
        dump.parent.mkdir(parents=True, exist_ok=True)
        dump.write_text(json.dumps(self.ledger()), encoding="utf-8")
        self.host.state.mkdir(exist_ok=True)
        shutil.copyfile(dump, reset_database.archive_path(self.host, name))
        counts = reset_database.parse_counts(COUNTS[self.ledger()])
        self.record.write_text(json.dumps({"object": name, "counts": counts}), encoding="utf-8")
        self.runs.append(name)
        if migrates:
            release_record.record_session(self.host, self.record, TARGET)
            self.load("newer")
        return name

    def kept(self) -> list[str]:
        return sorted(path.name for path in self.host.state.iterdir())


# Each maintenance as the events that left it, and the object that holds what the previous
# release served once the database changed (None: unchanged, recovered with abort).
SCENARIOS: dict[str, tuple[tuple[str, ...], str | None]] = {
    "release failed before migrate": (("fails",), None),
    "release failed in migrate": (("migrates",), "first run"),
    "retry failed before its migrate": (("migrates", "fails"), "first run"),
    "retry failed in its migrate": (("migrates", "migrates"), "first run"),
    "prepared, release failed before migrate": (("prepare", "fails"), None),
    "prepared, release failed in migrate": (("prepare", "migrates"), "archive"),
    "reset, release failed before migrate": (("prepare", "reset", "fails"), "archive"),
    "reset, release failed in migrate": (("prepare", "reset", "migrates"), "archive"),
}


def maintenance_after(state: Path, scenario: str) -> tuple[Maintenance, str | None]:
    maintenance = Maintenance(state)
    events, kept = SCENARIOS[scenario]
    for event in events:
        match event:
            case "prepare":
                maintenance.prepare()
            case "reset":
                maintenance.reset()
            case _:
                maintenance.release(migrates=event == "migrates")
    if kept is None:
        return maintenance, None
    return maintenance, ARCHIVE if kept == "archive" else maintenance.runs[0]


def run_helper(root: Path, state: Path, arguments: str) -> subprocess.CompletedProcess[str]:
    running = left_running()["notice" if helper_keeps_notice(root) else "stopped"]
    return subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-I",
            "-c",
            MODEL,
            str(root),
            str(state),
            json.dumps(sorted(running)),
            str(state / "host.json"),
            *arguments.split(),
        ],
        capture_output=True,
        text=True,
        check=False,
    )


@contextlib.contextmanager
def counted_copy(_host: reset_database.Host, archive: Path) -> Iterator[Callable[[str], str]]:
    yield lambda _sql: COUNTS[json.loads(archive.read_text(encoding="utf-8"))]


@pytest.fixture(autouse=True)
def unsynced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reset_database, "sync", lambda path: None)
    monkeypatch.setattr(reset_database, "throwaway_copy", counted_copy)


@pytest.fixture(autouse=True)
def broker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeCommands:
    """The broker reads a next-step text makes: current's image opened the data and serves it."""
    commands = FakeCommands(tmp_path)
    monkeypatch.setattr(
        reset_database, "capture", lambda command, **_options: commands(command).stdout
    )
    return commands


def test_the_stop_path_keeps_the_notice_only_for_a_helper_that_runs_beside_it() -> None:
    running = left_running()

    assert {"gateway", "maintenance"} <= running["notice"]
    assert running["notice"] & reset_database.APPLICATION_SERVICES == set()
    assert running["stopped"] == {"postgres", "rabbitmq"}
    assert running["notice"] & first_upgrade_application() == {"gateway"}
    assert running["stopped"] & first_upgrade_application() == set()


def test_the_stop_path_asks_the_helper_before_it_chooses_the_gateway_state() -> None:
    cleanup = function_body("cleanup")

    assert "if [[ -z $previous ]] || helper_keeps_notice; then notice=1; fi" in cleanup
    assert cleanup.index("notice=1; fi") < cleanup.index("      stop_application\n")
    assert "if (( notice == 1 )); then" in stop_path()


def test_the_installer_asks_the_previous_helper_whether_the_notice_may_stay(
    tmp_path: Path,
) -> None:
    current = tmp_path / "current"
    shutil.copytree(DEPLOY, current / "deploy", ignore=shutil.ignore_patterns("__pycache__"))
    legacy = tmp_path / "legacy" / "deploy"
    legacy.mkdir(parents=True)
    (legacy / "reset_database.py").write_text(
        f"STOP_ORDER = {FIRST_UPGRADE_STOP_ORDER!r}\n"
        "APPLICATION_SERVICES = frozenset(s for _, group in STOP_ORDER for s in group)\n",
        encoding="utf-8",
    )

    assert helper_keeps_notice(current)
    assert not helper_keeps_notice(legacy.parent)
    assert not helper_keeps_notice(tmp_path / "missing")


def test_main_helper_at_the_first_upgrade_has_the_recorded_drain_order(tmp_path: Path) -> None:
    helper = first_upgrade_helper(tmp_path / "main")
    tree = ast.parse((helper / "deploy" / "reset_database.py").read_text(encoding="utf-8"))
    (order,) = [
        node.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "STOP_ORDER" for target in node.targets
        )
    ]

    assert ast.literal_eval(order) == FIRST_UPGRADE_STOP_ORDER
    assert not helper_keeps_notice(helper)


@pytest.mark.parametrize(("state", "accepted"), [("stopped", True), ("notice", False)])
def test_main_helper_guards_judge_the_state_the_stop_path_leaves(
    tmp_path: Path, state: str, accepted: bool
) -> None:
    helper = first_upgrade_helper(tmp_path / "main")
    marker = tmp_path / "release-blocked"
    marker.write_text("identity")
    driver = (
        "import sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from deploy import reset_database as helper\n"
        "helper.running_services = lambda _host: set(sys.argv[3].split())\n"
        "host = helper.Host(config=Path('host.json'), release=Path(sys.argv[1]),\n"
        "                   bucket='bucket', runtime_version='1', marker=Path(sys.argv[2]))\n"
        "try:\n"
        "    helper.require_maintenance(host)\n"
        "except helper.RefusedError as error:\n"
        "    sys.exit(str(error))\n"
    )

    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-I",
            "-c",
            driver,
            str(helper),
            str(marker),
            " ".join(sorted(left_running()[state])),
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert (result.returncode == 0) is accepted, result.stderr
    if not accepted:
        assert "Application containers still run: gateway." in result.stderr


@pytest.mark.parametrize("helper", ["current", "main"])
@pytest.mark.parametrize("scenario", SCENARIOS)
def test_the_printed_recovery_serves_what_the_previous_release_served(
    tmp_path: Path, helper: str, scenario: str
) -> None:
    root = helper_root(helper, tmp_path)
    maintenance, kept = maintenance_after(tmp_path / "host", scenario)
    arguments = "abort" if kept is None else f"restore --confirm {kept}"
    printed = release_record.recovery(maintenance.host, UNCHANGED)

    result = run_helper(root, maintenance.state, arguments)

    assert maintenance.host.command(arguments) in printed
    assert printed.count("reset_database.py") == 1
    assert result.returncode == 0, result.stderr
    assert (maintenance.state / "served").read_text(encoding="utf-8") == "current"
    assert not maintenance.host.marker.exists()


@pytest.mark.parametrize("helper", ["current", "main"])
@pytest.mark.parametrize("scenario", [name for name, (_, kept) in SCENARIOS.items() if kept])
def test_once_the_database_changed_the_helper_refuses_every_other_recovery(
    tmp_path: Path, helper: str, scenario: str
) -> None:
    root = helper_root(helper, tmp_path)
    maintenance, kept = maintenance_after(tmp_path / "host", scenario)
    session = maintenance.host.session.read_bytes()
    ledger = maintenance.ledger()
    others = [f"restore --confirm {name}" for name in maintenance.runs if name != kept]

    for arguments in ["abort", *others]:
        result = run_helper(root, maintenance.state, arguments)

        assert result.returncode == 2, (arguments, result.stderr)
        assert f"restore --confirm {kept}" in result.stderr
        assert maintenance.host.session.read_bytes() == session
        assert maintenance.ledger() == ledger
        assert not (maintenance.state / "served").exists()


@pytest.mark.parametrize("helper", ["current", "main"])
@pytest.mark.parametrize(
    "content",
    [
        "not json",
        json.dumps([ARCHIVE]),
        json.dumps({key: REPLACED[key] for key in ("marker", "object", "replaced")}),
        json.dumps(REPLACED | {"object": "postgres/x.dump; touch /x"}),
    ],
)
def test_an_unreadable_session_is_named_and_no_recovery_is_printed(
    tmp_path: Path, helper: str, content: str
) -> None:
    root = helper_root(helper, tmp_path)
    maintenance = Maintenance(tmp_path / "host")
    maintenance.host.marker.write_text("m", encoding="utf-8")
    maintenance.host.state.mkdir()
    maintenance.host.session.write_text(content, encoding="utf-8")

    printed = release_record.recovery(maintenance.host, UNCHANGED)

    assert str(maintenance.host.session) in printed
    assert "reset_database.py" not in printed
    assert "touch" not in printed
    for arguments in ("abort", f"restore --confirm {ARCHIVE}"):
        result = run_helper(root, maintenance.state, arguments)
        assert result.returncode != 0, (arguments, result.stderr)
        assert not (maintenance.state / "served").exists()


@pytest.mark.parametrize(
    ("marker", "identity"), [("", None), ("reset-session\n", "reset-session"), ("stale", "stale")]
)
def test_the_record_names_this_runs_dump_when_no_session_holds_the_marker(
    tmp_path: Path, marker: str, identity: str | None
) -> None:
    maintenance = Maintenance(tmp_path / "host")
    maintenance.host.marker.write_text(marker, encoding="utf-8")
    ended = reset_database.Session(marker="ended", object=ARCHIVE, release="old", replaced=True)
    reset_database.save_session(maintenance.host, ended)

    name = maintenance.release(migrates=True)

    held = maintenance.host.marker.read_text(encoding="utf-8").strip()
    assert held == identity if identity else re.fullmatch(r"[0-9a-f]{32}", held)
    assert json.loads(maintenance.host.session.read_text(encoding="utf-8")) == {
        "marker": held,
        "object": name,
        "release": "current",
        "replaced": True,
        "target": TARGET,
        "quiet_since_dump": True,
    }


def test_the_record_keeps_a_prepared_reset_archive_and_marks_it_replaced(tmp_path: Path) -> None:
    maintenance = Maintenance(tmp_path / "host")
    maintenance.prepare(release=PREPARED_UNDER)

    maintenance.release(migrates=True)

    assert json.loads(maintenance.host.session.read_text(encoding="utf-8")) == {
        "marker": "prepared-identity",
        "object": ARCHIVE,
        "release": PREPARED_UNDER,
        "replaced": True,
        "target": TARGET,
        "quiet_since_dump": True,
    }


def test_the_record_leaves_a_replaced_session_of_the_same_target_unchanged(
    tmp_path: Path,
) -> None:
    maintenance = Maintenance(tmp_path / "host")
    maintenance.release(migrates=True)
    session = maintenance.host.session.read_bytes()
    marker = maintenance.host.marker.read_bytes()

    kept = release_record.record_session(maintenance.host, tmp_path / "missing.json", TARGET)

    assert kept.object == maintenance.runs[0]
    assert maintenance.host.session.read_bytes() == session
    assert maintenance.host.marker.read_bytes() == marker


def test_each_attempt_records_its_target_and_keeps_the_recovery_point(tmp_path: Path) -> None:
    maintenance = Maintenance(tmp_path / "host")
    maintenance.release(migrates=True)
    marker = maintenance.host.marker.read_bytes()

    kept = release_record.record_session(maintenance.host, tmp_path / "missing.json", OTHER_TARGET)

    assert json.loads(maintenance.host.session.read_text(encoding="utf-8")) == {
        "marker": marker.decode().strip(),
        "object": maintenance.runs[0],
        "release": "current",
        "replaced": True,
        "target": OTHER_TARGET,
        "quiet_since_dump": True,
    }
    assert kept.target == OTHER_TARGET
    assert maintenance.host.marker.read_bytes() == marker


@pytest.mark.parametrize("prepared", [False, True])
def test_the_recorded_session_has_the_shape_the_serving_helper_reads(
    tmp_path: Path, prepared: bool
) -> None:
    maintenance = Maintenance(tmp_path / "host")
    if prepared:
        maintenance.prepare()

    maintenance.release(migrates=True)

    written = json.loads(maintenance.host.session.read_text(encoding="utf-8"))
    assert set(written) == {"marker", "object", "release", "replaced", "target", "quiet_since_dump"}
    keys = ("marker", "object", "release", "replaced", "quiet_since_dump")
    assert [type(written[key]) for key in keys] == [str, str, str, bool, bool]
    session = reset_database.current_session(maintenance.host)
    assert session is not None
    assert dataclasses.asdict(session) == written | {"restoring": False}


@pytest.mark.parametrize(
    "record", [None, {"object": "postgres/x.dump; touch /x"}, {"object": "postgres/../x.dump"}]
)
def test_the_record_refuses_without_a_valid_pre_release_object_and_writes_nothing(
    tmp_path: Path, record: dict[str, str] | None
) -> None:
    maintenance = Maintenance(tmp_path / "host")
    maintenance.host.marker.touch()
    path = tmp_path / "prerelease-backup.json"
    if record is not None:
        path.write_text(json.dumps(record), encoding="utf-8")

    with pytest.raises(ValueError, match="pre-release object"):
        release_record.record_session(maintenance.host, path, TARGET)

    assert maintenance.host.marker.read_text(encoding="utf-8") == ""
    assert not maintenance.host.session.exists()


def test_the_record_refuses_an_unreadable_session_and_leaves_it(tmp_path: Path) -> None:
    maintenance = Maintenance(tmp_path / "host")
    maintenance.host.marker.write_text("m", encoding="utf-8")
    maintenance.host.state.mkdir()
    maintenance.host.session.write_text("not json", encoding="utf-8")
    record = tmp_path / "prerelease-backup.json"
    record.write_text(json.dumps({"object": ARCHIVE}), encoding="utf-8")

    with pytest.raises(ValueError, match="Expecting value"):
        release_record.record_session(maintenance.host, record, TARGET)

    assert maintenance.host.session.read_text(encoding="utf-8") == "not json"


@pytest.mark.parametrize("helper", ["current", "main"])
def test_both_helpers_read_the_session_the_installer_records(tmp_path: Path, helper: str) -> None:
    root = helper_root(helper, tmp_path)
    maintenance = Maintenance(tmp_path / "host")
    maintenance.release(migrates=True)

    result = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-c", READ, str(root), str(maintenance.state)],
        capture_output=True,
        text=True,
        check=True,
    )

    read = json.loads(result.stdout)
    assert read.pop("restoring", False) is False
    written = json.loads(maintenance.host.session.read_text(encoding="utf-8"))
    if helper != "current":
        del written["target"]
    assert read == written


@pytest.mark.parametrize("helper", ["current", "main", "previous"])
@pytest.mark.parametrize("scenario", ["release failed in migrate", "retry failed in its migrate"])
def test_the_printed_restore_serves_from_the_kept_archive_once_the_bucket_lost_the_dump(
    tmp_path: Path, helper: str, scenario: str
) -> None:
    root = helper_root(helper, tmp_path)
    maintenance, kept = maintenance_after(tmp_path / "host", scenario)
    shutil.rmtree(maintenance.state / "bucket")

    result = run_helper(root, maintenance.state, f"restore --confirm {kept}")

    assert result.returncode == 0, result.stderr
    assert (maintenance.state / "served").read_text(encoding="utf-8") == "current"


def test_the_record_keeps_the_dump_with_the_counts_of_its_throwaway_restore(
    tmp_path: Path,
) -> None:
    maintenance = Maintenance(tmp_path / "host")

    name = maintenance.release(migrates=True)

    archive = reset_database.archive_path(maintenance.host, name)
    record = reset_database.load_record(maintenance.host, name)
    assert record == reset_database.Record(
        object=name,
        sha256=reset_database.file_sha256(archive),
        counts={"django_migrations": 40, "plants_plant": 3},
    )
    assert maintenance.kept() == sorted(
        [archive.name, archive.with_suffix(".json").name, "session.json"]
    )


@pytest.mark.parametrize(
    ("ledger", "dumped", "message"),
    [
        ("empty", None, "holds no applied migration"),
        ("current", {"django_migrations": 40, "plants_plant": 4}, "row counts differ"),
    ],
)
def test_the_record_refuses_a_dump_no_release_could_serve_and_keeps_nothing(
    tmp_path: Path, ledger: str, dumped: dict[str, int] | None, message: str
) -> None:
    maintenance = Maintenance(tmp_path / "host")
    maintenance.load(ledger)
    name = maintenance.release(migrates=False)
    if dumped is not None:
        maintenance.record.write_text(json.dumps({"object": name, "counts": dumped}))

    with pytest.raises((ValueError, RuntimeError), match=message):
        release_record.record_session(maintenance.host, maintenance.record, TARGET)

    assert maintenance.host.marker.read_text(encoding="utf-8") == ""
    assert maintenance.kept() == []


def test_a_dump_the_throwaway_cannot_restore_is_not_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    maintenance = Maintenance(tmp_path / "host")
    maintenance.release(migrates=False)

    def broken(
        _host: reset_database.Host, archive: Path
    ) -> contextlib.AbstractContextManager[Callable[[str], str]]:
        raise subprocess.CalledProcessError(1, ["pg_restore"], stderr=archive.name)

    monkeypatch.setattr(reset_database, "throwaway_copy", broken)

    with pytest.raises(subprocess.CalledProcessError):
        release_record.record_session(maintenance.host, maintenance.record, TARGET)

    assert maintenance.kept() == []


def test_a_retry_drops_its_own_dump_and_keeps_the_first_runs_recovery_point(
    tmp_path: Path,
) -> None:
    maintenance = Maintenance(tmp_path / "host")
    first = maintenance.release(migrates=True)
    files = maintenance.kept()

    maintenance.release(migrates=True)

    assert maintenance.kept() == files
    assert reset_database.archive_path(maintenance.host, first).name in files


def test_a_prepared_reset_keeps_its_archive_and_the_release_drops_its_dump(tmp_path: Path) -> None:
    maintenance = Maintenance(tmp_path / "host")
    maintenance.prepare()
    files = maintenance.kept()

    maintenance.release(migrates=True)

    assert maintenance.kept() == files


def state_after_maintenances(tmp_path: Path) -> Maintenance:
    maintenance = Maintenance(tmp_path / "host")
    maintenance.prepare()
    maintenance.host.marker.unlink()
    maintenance.release(migrates=True)
    reset_database.archive_path(maintenance.host, maintenance.runs[0]).with_suffix(
        ".partial"
    ).write_bytes(b"")
    return maintenance


def test_the_end_of_a_successful_release_removes_its_pre_release_archives_and_the_session(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    maintenance = state_after_maintenances(tmp_path)
    monkeypatch.setattr(reset_database, "load_host", lambda config: maintenance.host)
    maintenance.host.marker.unlink()

    assert release_record.main(["/etc/pyracast/host.json", "end"]) == 0

    assert all("-prerelease-" not in name for name in maintenance.kept())
    assert maintenance.kept() == sorted(
        [
            reset_database.archive_path(maintenance.host, ARCHIVE).name,
            reset_database.record_path(maintenance.host, ARCHIVE).name,
            reset_database.archive_path(maintenance.host, reset_database.export_name(ARCHIVE)).name,
        ]
    )
    assert str(maintenance.host.state) in capsys.readouterr().out


def test_the_end_step_leaves_an_open_maintenance_alone(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    maintenance = state_after_maintenances(tmp_path)
    monkeypatch.setattr(reset_database, "load_host", lambda config: maintenance.host)
    files = maintenance.kept()

    assert release_record.main(["/etc/pyracast/host.json", "end"]) == 1

    assert maintenance.kept() == files
    assert str(maintenance.host.marker) in capsys.readouterr().err


def test_the_end_step_on_a_host_without_kept_files_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    maintenance = Maintenance(tmp_path / "host")
    monkeypatch.setattr(reset_database, "load_host", lambda config: maintenance.host)

    assert release_record.main(["/etc/pyracast/host.json", "end"]) == 0
    assert not maintenance.host.state.exists()


def prerelease_files(maintenance: Maintenance) -> list[str]:
    return [name for name in maintenance.kept() if "-prerelease-" in name]


def test_discarding_without_a_held_session_removes_every_pre_release_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    maintenance = state_after_maintenances(tmp_path)
    monkeypatch.setattr(reset_database, "load_host", lambda config: maintenance.host)
    maintenance.host.marker.unlink()
    maintenance.release(migrates=False)
    session = maintenance.host.session.read_bytes()

    assert release_record.main(["/etc/pyracast/host.json", "discard"]) == 0

    assert prerelease_files(maintenance) == []
    assert reset_database.archive_path(maintenance.host, ARCHIVE).name in maintenance.kept()
    assert maintenance.host.session.read_bytes() == session
    assert str(maintenance.host.state) in capsys.readouterr().out


def test_discarding_keeps_the_dump_the_held_session_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    maintenance = cli_host(tmp_path, monkeypatch)
    first = maintenance.release(migrates=True)
    kept = maintenance.kept()
    maintenance.release(migrates=False)
    reset_database.archive_path(maintenance.host, first).with_suffix(".partial").write_bytes(b"")

    assert release_record.main(["/etc/pyracast/host.json", "discard"]) == 0

    assert maintenance.kept() == kept
    assert reset_database.archive_path(maintenance.host, first).name in kept


def test_discarding_beside_an_unreadable_session_removes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    maintenance = cli_host(tmp_path, monkeypatch)
    maintenance.release(migrates=False)
    maintenance.host.marker.write_text("m", encoding="utf-8")
    maintenance.host.session.write_text("not json", encoding="utf-8")
    files = maintenance.kept()

    assert release_record.main(["/etc/pyracast/host.json", "discard"]) == 1

    assert maintenance.kept() == files
    assert str(maintenance.host.session) in capsys.readouterr().err


def written_then_failed(path: Path) -> None:
    if path.name == "session.json":
        raise subprocess.CalledProcessError(1, ["sync", "-f", str(path)], stderr="disk failed")


@pytest.mark.parametrize(
    "failure", ["record", "marker", "session", "session synced", "session unreadable"]
)
def test_a_recovery_point_that_cannot_be_recorded_keeps_only_a_dump_the_session_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    maintenance = Maintenance(tmp_path / "host")
    name = maintenance.release(migrates=False)

    def failed(*_arguments: object) -> None:
        raise OSError("No space left on device")

    match failure:
        case "record":
            monkeypatch.setattr(reset_database, "save_record", failed)
        case "marker":
            monkeypatch.setattr(reset_database, "marker_identity", failed)
        case "session":
            monkeypatch.setattr(reset_database, "save_session", failed)
        case "session unreadable":

            def torn(host: reset_database.Host, _session: reset_database.Session) -> None:
                host.session.write_text("not json", encoding="utf-8")
                raise OSError("No space left on device")

            monkeypatch.setattr(reset_database, "save_session", torn)
        case _:
            monkeypatch.setattr(reset_database, "sync", written_then_failed)

    with pytest.raises((OSError, subprocess.CalledProcessError)):
        release_record.record_session(maintenance.host, maintenance.record, TARGET)

    if failure == "session unreadable":
        assert reset_database.archive_path(maintenance.host, name).name in maintenance.kept()
    elif failure == "session synced":
        archive = reset_database.archive_path(maintenance.host, name)
        assert maintenance.kept() == sorted(
            [archive.name, archive.with_suffix(".json").name, "session.json"]
        )
    else:
        assert prerelease_files(maintenance) == []


def cli_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Maintenance:
    maintenance = Maintenance(tmp_path / "host")
    monkeypatch.setattr(reset_database, "load_host", lambda config: maintenance.host)
    monkeypatch.setattr(release_record, "admission_host", lambda config: maintenance.host)
    return maintenance


def test_the_record_command_prints_the_recovery_point_and_the_recovery_reads_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    maintenance = cli_host(tmp_path, monkeypatch)
    name = maintenance.release(migrates=False)
    record = str(maintenance.record)

    assert release_record.main(["/etc/pyracast/host.json", "record", record, TARGET]) == 0
    assert name in capsys.readouterr().out
    assert maintenance.host.command(f"restore --confirm {name}") in release_record.recovery(
        maintenance.host, UNCHANGED
    )
    assert release_record.main(["/etc/pyracast/host.json"]) == 2


def test_a_record_that_cannot_be_written_fails_with_its_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    maintenance = cli_host(tmp_path, monkeypatch)
    maintenance.release(migrates=False)
    record = maintenance.record

    def failing_sync(path: Path) -> None:
        raise subprocess.CalledProcessError(1, ["sync", "-f", str(path)], stderr="disk failed")

    monkeypatch.setattr(reset_database, "sync", failing_sync)

    assert release_record.main(["/etc/pyracast/host.json", "record", str(record), TARGET]) == 1
    assert "disk failed" in capsys.readouterr().err


def test_the_record_commands_name_an_unreadable_host_configuration(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "host.json"
    config.write_text("{}", encoding="utf-8")

    assert release_record.main([str(config), "discard"]) == 1
    assert release_record.main([str(config), "record", str(tmp_path / "record.json"), TARGET]) == 1
    error = capsys.readouterr().err
    assert str(config) in error
    assert "backup_bucket" in error


def interrupted_restore(maintenance: Maintenance) -> None:
    maintenance.release(migrates=True)
    session = json.loads(maintenance.host.session.read_text(encoding="utf-8"))
    maintenance.host.session.write_text(json.dumps(session | {"restoring": True}))


def test_a_release_refuses_a_maintenance_an_interrupted_restore_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    maintenance = cli_host(tmp_path, monkeypatch)
    interrupted_restore(maintenance)
    session = maintenance.host.session.read_bytes()
    restore = maintenance.host.command(f"restore --confirm {maintenance.runs[0]}")

    assert release_record.main(["/etc/pyracast/host.json", "admit"]) == 2

    assert capsys.readouterr().err == (
        "An interrupted restore holds this maintenance; a release now would start on a partly "
        f"restored database. Run {restore} again first. Nothing was changed.\n"
    )
    assert maintenance.host.session.read_bytes() == session


@pytest.mark.parametrize(
    "scenario", ["no maintenance", "release failed in migrate", "prepared", "unreadable session"]
)
def test_a_release_is_admitted_unless_a_restore_holds_the_maintenance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    scenario: str,
) -> None:
    maintenance = cli_host(tmp_path, monkeypatch)
    match scenario:
        case "release failed in migrate":
            maintenance.release(migrates=True)
        case "prepared":
            maintenance.prepare()
        case "unreadable session":
            maintenance.host.marker.write_text("m", encoding="utf-8")
            maintenance.host.state.mkdir()
            maintenance.host.session.write_text("not json", encoding="utf-8")

    assert release_record.main(["/etc/pyracast/host.json", "admit"]) == 0

    assert capsys.readouterr() == ("", "")


# Host configurations that lack or break a setting admit's question does not need.
UNRELATED_CONFIGURATIONS = {
    "no runtime secret version": '{"backup_bucket": "pyracast-backups"}',
    "no backup bucket": '{"runtime_secret_version": "1"}',
    "invalid backup bucket": '{"backup_bucket": "Not a bucket", "runtime_secret_version": "1"}',
    "unreadable": "not json",
}


def configured_at_host_paths(
    maintenance: Maintenance, configuration: str, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """The real host configuration file, with the host's fixed paths moved into the test's state."""
    config = maintenance.state.parent / "host.json"
    config.write_text(UNRELATED_CONFIGURATIONS[configuration], encoding="utf-8")
    located = functools.partial(
        reset_database.Host, marker=maintenance.host.marker, state=maintenance.host.state
    )
    monkeypatch.setattr(reset_database, "Host", located)
    monkeypatch.setattr(release_record, "Host", located)
    return config


@pytest.mark.parametrize("configuration", UNRELATED_CONFIGURATIONS)
def test_a_claimed_restore_refuses_a_release_whatever_else_the_configuration_holds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    configuration: str,
) -> None:
    maintenance = Maintenance(tmp_path / "host")
    interrupted_restore(maintenance)
    config = configured_at_host_paths(maintenance, configuration, monkeypatch)
    restore = dataclasses.replace(maintenance.host, config=config).command(
        f"restore --confirm {maintenance.runs[0]}"
    )

    assert release_record.main([str(config), "admit"]) == 2

    assert capsys.readouterr().err == (
        "An interrupted restore holds this maintenance; a release now would start on a partly "
        f"restored database. Run {restore} again first. Nothing was changed.\n"
    )


@pytest.mark.parametrize("configuration", UNRELATED_CONFIGURATIONS)
def test_an_unclaimed_marker_admits_a_release_whatever_else_the_configuration_holds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    configuration: str,
) -> None:
    maintenance = Maintenance(tmp_path / "host")
    maintenance.release(migrates=True)
    config = configured_at_host_paths(maintenance, configuration, monkeypatch)

    assert release_record.main([str(config), "admit"]) == 0

    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(
    "arguments",
    [["record", "prerelease-backup.json"], ["record", "prerelease-backup.json", "current"]],
)
def test_a_record_without_a_release_directory_name_is_a_usage_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arguments: list[str]
) -> None:
    maintenance = cli_host(tmp_path, monkeypatch)

    assert release_record.main(["/etc/pyracast/host.json", *arguments]) == 2

    assert not maintenance.host.session.exists()


RUN = "a" * 40 + "-77-1"
OTHER_RUN = "b" * 40 + "-78-1"
HELD_REVISION = "c" * 40
HELD_RELEASE = HELD_REVISION + "-" + "d" * 12
SERVING = "1" * 40 + "-222222222222"
PROMOTED = "3" * 40 + "-444444444444"
PRERESET = "postgres/2026/12/09/20261209T090000Z-prereset-0123456789abcdef.dump"
HELPER_IDENTITY = "0123456789abcdef0123456789abcdef"


class Gate:
    """The host as admit finds it: marker, session and run claim at their places."""

    def __init__(self, root: Path) -> None:
        releases = root / "opt" / "releases"
        for name in (SERVING, PROMOTED):
            (releases / name).mkdir(parents=True)
        current = root / "opt" / "current"
        current.symlink_to(releases / SERVING)
        lib = root / "lib"
        lib.mkdir()
        self.host = reset_database.Host(
            config=Path("/etc/pyracast/host.json"),
            release=current,
            bucket="",
            runtime_version="",
            marker=lib / "release-blocked",
            state=lib / "reset",
        )

    def mark(self, kind: str) -> None:
        texts = {
            "installer": json.dumps({"revision": "f" * 40, "started_at": "2026-12-09T10:00:00Z"}),
            "helper": HELPER_IDENTITY,
            "empty": "",
            "unrecognised": "operator note",
        }
        self.host.marker.write_text(texts[kind] + "\n", encoding="utf-8")

    def hold(self, **changes: object) -> None:
        values: dict[str, object] = {
            "marker": self.host.marker.read_text(encoding="utf-8").strip(),
            "object": PRERESET,
            "release": SERVING,
            "replaced": True,
        }
        self.host.state.mkdir(exist_ok=True)
        self.host.session.write_text(json.dumps(values | changes), encoding="utf-8")

    def claim(self, content: str | None) -> None:
        if content is not None:
            self.host.release_run.write_text(content, encoding="utf-8")

    def claimed(self) -> bytes | None:
        path = self.host.release_run
        return path.read_bytes() if path.is_file() else None


@pytest.fixture
def gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Gate:
    gate = Gate(tmp_path)
    monkeypatch.setattr(release_record, "admission_host", lambda config: gate.host)
    return gate


def admitted(capsys: pytest.CaptureFixture[str], *options: str) -> tuple[int, str]:
    status = release_record.main(["/etc/pyracast/host.json", "admit", *options])
    out, err = capsys.readouterr()
    assert out == ""
    return status, err


def hold_text(gate: Gate, revision: str = HELD_REVISION) -> str:
    return (
        f"Release {revision} was not installed: production is blocked by an earlier release or a "
        f"reset session ({gate.host.marker}). Nothing was changed. Recover it as the release log "
        "of that attempt says, then dispatch Release or re-run this run.\n"
    )


RETRY_REFUSED = (
    "This maintenance is not this release's: an operator acted on it after the first try. The "
    "automatic retry changed nothing; release again by hand when the operator is done.\n"
)


def claim_unreadable(gate: Gate) -> str:
    return (
        f"The release run claim {gate.host.release_run} cannot be read as a run's; the automatic "
        "retry changed nothing. Release again by hand.\n"
    )


@pytest.mark.parametrize(
    ("marker", "options", "run"),
    [
        (None, ["--run", RUN], RUN),
        ("installer", ["--run", RUN], RUN),
        ("helper", ["--run", RUN], RUN),
        (None, ["--automatic", HELD_RELEASE, "--run", OTHER_RUN], OTHER_RUN),
    ],
)
def test_an_admitted_first_try_claims_the_maintenance_for_its_run(
    gate: Gate,
    capsys: pytest.CaptureFixture[str],
    marker: str | None,
    options: list[str],
    run: str,
) -> None:
    if marker is not None:
        gate.mark(marker)

    assert admitted(capsys, *options) == (0, "")

    assert gate.claimed() == f"{run}\n".encode()


@pytest.mark.parametrize(
    ("claim", "retry"),
    [
        (None, False),
        ("withdrawn\n", False),
        (f"{RUN}\n", False),
        (None, True),
        (f"{RUN}\n", True),
    ],
)
def test_a_held_automatic_try_writes_no_claim(
    gate: Gate, capsys: pytest.CaptureFixture[str], claim: str | None, retry: bool
) -> None:
    gate.mark("installer")
    gate.claim(claim)
    before = gate.claimed()
    options = ["--automatic", HELD_RELEASE, "--run", OTHER_RUN, *(["--retry"] if retry else [])]

    assert admitted(capsys, *options) == (3, hold_text(gate))

    assert gate.claimed() == before


def test_an_automatic_release_without_a_run_is_held_under_a_marker(
    gate: Gate, capsys: pytest.CaptureFixture[str]
) -> None:
    gate.mark("helper")

    assert admitted(capsys, "--automatic", HELD_RELEASE) == (3, hold_text(gate))

    assert gate.claimed() is None


@pytest.mark.parametrize(
    "maintenance",
    [
        "no marker",
        "installer marker",
        "installer marker with a session",
        "helper marker after reset",
        "helper marker after prepare",
    ],
)
@pytest.mark.parametrize("automatic", [False, True])
@pytest.mark.parametrize("claim", [f"{RUN}\n", RUN])
def test_a_second_try_continues_the_maintenance_its_first_try_claimed(
    gate: Gate,
    capsys: pytest.CaptureFixture[str],
    maintenance: str,
    automatic: bool,
    claim: str,
) -> None:
    match maintenance:
        case "installer marker":
            gate.mark("installer")
        case "installer marker with a session":
            gate.mark("installer")
            gate.hold(object="postgres/2026/12/09/20261209T100000Z-prerelease-0123.dump")
        case "helper marker after reset":
            gate.mark("helper")
            gate.hold()
        case "helper marker after prepare":
            gate.mark("helper")
            gate.hold(replaced=False)
    gate.claim(claim)
    options = [*(["--automatic", HELD_RELEASE] if automatic else []), "--run", RUN, "--retry"]

    assert admitted(capsys, *options) == (0, "")

    assert gate.claimed() == claim.encode()


@pytest.mark.parametrize(
    "maintenance",
    [
        "empty marker",
        "unrecognised marker",
        "session replaced as text",
        "session target outside the releases",
        "session path is a directory",
        "marker that cannot be read",
        "marker that is not text",
    ],
)
def test_a_second_try_refuses_a_maintenance_its_first_try_did_not_leave(
    gate: Gate, capsys: pytest.CaptureFixture[str], maintenance: str
) -> None:
    match maintenance:
        case "empty marker":
            gate.mark("empty")
        case "unrecognised marker":
            gate.mark("unrecognised")
        case "session replaced as text":
            gate.mark("helper")
            gate.hold(replaced="false")
        case "session target outside the releases":
            gate.mark("installer")
            gate.hold(target="5" * 40 + "-666666666666")
        case "session path is a directory":
            gate.mark("installer")
            gate.host.session.mkdir(parents=True)
        case "marker that cannot be read":
            gate.host.marker.mkdir()
        case "marker that is not text":
            gate.host.marker.write_bytes(b"\xff\xfe")
    gate.claim(f"{RUN}\n")

    assert admitted(capsys, "--automatic", HELD_RELEASE, "--run", RUN, "--retry") == (
        2,
        RETRY_REFUSED,
    )

    assert gate.claimed() == f"{RUN}\n".encode()


@pytest.mark.parametrize("marker", [None, "installer", "helper", "empty"])
def test_a_second_try_refuses_once_a_helper_command_withdrew_the_claim(
    gate: Gate, capsys: pytest.CaptureFixture[str], marker: str | None
) -> None:
    if marker is not None:
        gate.mark(marker)
    gate.claim("withdrawn\n")

    assert admitted(capsys, "--automatic", HELD_RELEASE, "--run", RUN, "--retry") == (
        2,
        RETRY_REFUSED,
    )

    assert gate.claimed() == b"withdrawn\n"


@pytest.mark.parametrize("marker", [None, "installer", "helper", "empty"])
def test_a_second_try_refuses_once_a_helper_command_withdrew_its_own_runs_claim(
    gate: Gate, capsys: pytest.CaptureFixture[str], marker: str | None
) -> None:
    if marker is not None:
        gate.mark(marker)
    gate.claim(f"withdrawn {RUN}\n")

    assert admitted(capsys, "--automatic", HELD_RELEASE, "--run", RUN, "--retry") == (
        2,
        RETRY_REFUSED,
    )

    assert gate.claimed() == f"withdrawn {RUN}\n".encode()


@pytest.mark.parametrize(
    ("marker", "automatic", "admits"),
    [
        (None, True, True),
        ("installer", True, False),
        ("helper", True, False),
        ("helper", False, True),
    ],
)
def test_a_second_try_after_another_runs_withdrawal_is_judged_as_a_first_try(
    gate: Gate,
    capsys: pytest.CaptureFixture[str],
    marker: str | None,
    automatic: bool,
    admits: bool,
) -> None:
    if marker is not None:
        gate.mark(marker)
    gate.claim(f"withdrawn {OTHER_RUN}\n")
    before = gate.claimed()
    options = [*(["--automatic", HELD_RELEASE] if automatic else []), "--run", RUN, "--retry"]

    status = admitted(capsys, *options)

    if admits:
        assert status == (0, "")
        assert gate.claimed() == f"{RUN}\n".encode()
    else:
        assert status == (3, hold_text(gate))
        assert gate.claimed() == before


@pytest.mark.parametrize("claim", ["x\n", f"{RUN} more\n", f"{RUN} \n", f"{RUN}\n\n", ""])
def test_a_second_try_refuses_a_claim_that_names_no_run(
    gate: Gate, capsys: pytest.CaptureFixture[str], claim: str
) -> None:
    gate.mark("installer")
    gate.claim(claim)

    assert admitted(capsys, "--run", RUN, "--retry") == (2, claim_unreadable(gate))

    assert gate.claimed() == claim.encode()


def test_a_second_try_refuses_a_claim_it_cannot_read(
    gate: Gate, capsys: pytest.CaptureFixture[str]
) -> None:
    gate.host.release_run.mkdir()

    assert admitted(capsys, "--run", RUN, "--retry") == (2, claim_unreadable(gate))

    assert gate.host.release_run.is_dir()


@pytest.mark.parametrize("claim", [None, f"{OTHER_RUN}\n"])
@pytest.mark.parametrize("marker", [None, "installer"])
def test_a_second_try_whose_first_was_never_admitted_is_judged_as_a_first_try(
    gate: Gate, capsys: pytest.CaptureFixture[str], claim: str | None, marker: str | None
) -> None:
    if marker is not None:
        gate.mark(marker)
    gate.claim(claim)

    assert admitted(capsys, "--run", RUN, "--retry") == (0, "")

    assert gate.claimed() == f"{RUN}\n".encode()


def test_a_claim_that_cannot_be_written_stops_the_release(
    gate: Gate, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def failing_sync(path: Path) -> None:
        raise subprocess.CalledProcessError(1, ["sync", "-f", str(path)])

    monkeypatch.setattr(reset_database, "sync", failing_sync)

    assert admitted(capsys, "--run", RUN) == (
        1,
        f"The release run claim {gate.host.release_run} could not be written; the release did "
        "not start.\n",
    )


@pytest.mark.parametrize(
    ("claim", "options"),
    [
        ("withdrawn\n", ["--run", RUN, "--retry"]),
        (f"{RUN}\n", ["--automatic", HELD_RELEASE, "--run", RUN, "--retry"]),
        (None, ["--automatic", HELD_RELEASE, "--run", OTHER_RUN]),
    ],
)
@pytest.mark.parametrize("replaced", [True, False])
def test_an_interrupted_restore_refuses_before_the_claim_is_read(
    gate: Gate,
    capsys: pytest.CaptureFixture[str],
    claim: str | None,
    options: list[str],
    replaced: bool,
) -> None:
    gate.mark("helper")
    gate.hold(restoring=True, replaced=replaced)
    gate.claim(claim)
    before = gate.claimed()
    restore = gate.host.command(f"restore --confirm {PRERESET}")

    assert admitted(capsys, *options) == (
        2,
        "An interrupted restore holds this maintenance; a release now would start on a partly "
        f"restored database. Run {restore} again first. Nothing was changed.\n",
    )

    assert gate.claimed() == before


@pytest.mark.parametrize("case", [*BROKER_CASES, "service container unchanged"])
def test_a_claimed_restore_refuses_a_release_with_the_step_the_broker_evidence_allows(
    gate: Gate, broker: FakeCommands, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    gate.mark("helper")
    gate.hold(restoring=True)
    if case in BROKER_CASES:
        arrange_broker(case, gate.host, broker)
    gate.claim(f"{RUN}\n")
    kept = {path: path.read_bytes() for path in (gate.host.marker, gate.host.session)}
    restore = gate.host.command(f"restore --confirm {PRERESET}")
    step = (
        broker_step(case, gate.host, claimed=True)
        if case in BROKER_CASES
        else f"Run {restore} again first."
    )

    assert admitted(capsys, "--run", RUN) == (
        2,
        "An interrupted restore holds this maintenance; a release now would start on a partly "
        f"restored database. {step} Nothing was changed.\n",
    )

    assert gate.claimed() == f"{RUN}\n".encode()
    assert {path: path.read_bytes() for path in kept} == kept
    reads = (" config --format json --no-env-resolution", " ps --all --quiet rabbitmq", "inspect")
    assert all(any(read in " ".join(call) for read in reads) for call in broker.calls)


SERVING_COMMIT = SERVING.partition("-")[0]
FAILED_COMMIT = "f" * 40


@pytest.fixture
def commits(tmp_path: Path) -> Callable[..., list[str]]:
    def listed(*contained: str) -> list[str]:
        path = tmp_path / "commits"
        path.write_text("".join(f"{commit}\n" for commit in contained), encoding="utf-8")
        return ["--commits", str(path)]

    return listed


@pytest.mark.parametrize("marker", [None, "helper", "installer"])
@pytest.mark.parametrize("retry", [False, True])
def test_a_release_that_does_not_contain_the_serving_commit_is_never_admitted(
    gate: Gate,
    capsys: pytest.CaptureFixture[str],
    commits: Callable[..., list[str]],
    marker: str | None,
    retry: bool,
) -> None:
    if marker is not None:
        gate.mark(marker)
    options = [*commits(HELD_REVISION), "--automatic", HELD_RELEASE, "--run", RUN]

    assert admitted(capsys, *options, *(["--retry"] if retry else [])) == (
        release_record.OVERTAKEN,
        f"Production runs {SERVING_COMMIT}, which this release does not contain; "
        "nothing was changed.\n",
    )

    assert gate.claimed() is None


def test_a_release_that_contains_the_serving_commit_or_is_it_is_admitted(
    gate: Gate, capsys: pytest.CaptureFixture[str], commits: Callable[..., list[str]]
) -> None:
    for contained in ([HELD_REVISION, SERVING_COMMIT], [SERVING_COMMIT]):
        assert admitted(capsys, *commits(*contained), "--run", RUN) == (0, "")
    assert gate.claimed() == f"{RUN}\n".encode()


def test_an_automatic_release_installs_no_other_build_of_the_serving_commit(
    gate: Gate, capsys: pytest.CaptureFixture[str], commits: Callable[..., list[str]]
) -> None:
    rebuilt = f"{SERVING_COMMIT}-{'d' * 12}"
    automatic = [*commits(SERVING_COMMIT), "--automatic", rebuilt, "--run", RUN]

    assert admitted(capsys, *automatic) == (
        release_record.OVERTAKEN,
        f"Production already runs {SERVING_COMMIT}; nothing was changed.\n",
    )
    assert gate.claimed() is None
    assert admitted(capsys, *automatic, "--retry") == (0, "")
    gate.mark("installer")
    assert admitted(capsys, *automatic) == (3, hold_text(gate, SERVING_COMMIT))


def test_an_automatic_release_of_the_serving_images_is_admitted_to_check_them(
    gate: Gate, capsys: pytest.CaptureFixture[str], commits: Callable[..., list[str]]
) -> None:
    automatic = [*commits(SERVING_COMMIT), "--automatic", SERVING, "--run", RUN]

    assert admitted(capsys, *automatic) == (0, "")


def test_the_first_release_of_a_host_is_admitted(
    gate: Gate, capsys: pytest.CaptureFixture[str], commits: Callable[..., list[str]]
) -> None:
    gate.host.release.unlink()

    assert admitted(capsys, *commits(HELD_REVISION), "--run", RUN) == (0, "")


def test_a_release_is_refused_while_the_serving_release_cannot_be_named(
    gate: Gate, capsys: pytest.CaptureFixture[str], commits: Callable[..., list[str]]
) -> None:
    gate.host.release.unlink()
    gate.host.release.symlink_to(gate.host.release.parent / "releases")

    status, text = admitted(capsys, *commits(HELD_REVISION), "--run", RUN)

    assert (status, gate.claimed()) == (2, None)
    assert "names no release (releases)" in text


@pytest.mark.parametrize("content", [None, "", "HEAD\n"])
def test_a_release_whose_commits_cannot_be_read_is_refused(
    gate: Gate, tmp_path: Path, capsys: pytest.CaptureFixture[str], content: str | None
) -> None:
    path = tmp_path / "commits"
    if content is not None:
        path.write_text(content, encoding="utf-8")

    status, text = admitted(capsys, "--commits", str(path), "--run", RUN)

    assert (status, gate.claimed()) == (2, None)
    assert text.startswith("The commits of this release cannot be read (")


@pytest.mark.parametrize("session", [None, "{"])
def test_an_operator_never_installs_a_release_older_than_the_one_that_failed(
    gate: Gate,
    capsys: pytest.CaptureFixture[str],
    commits: Callable[..., list[str]],
    session: str | None,
) -> None:
    gate.mark("installer")
    if session is not None:
        gate.host.state.mkdir()
        gate.host.session.write_text(session, encoding="utf-8")

    status, text = admitted(capsys, *commits(HELD_REVISION, SERVING_COMMIT), "--run", RUN)

    assert (status, gate.claimed()) == (2, None)
    assert text.startswith(f"The release of {FAILED_COMMIT} failed in this maintenance")
    contained = commits(HELD_REVISION, FAILED_COMMIT, SERVING_COMMIT)
    assert admitted(capsys, *contained, "--run", RUN) == (0, "")


@pytest.mark.parametrize("marker", ["installer", "helper"])
def test_a_release_must_contain_the_last_one_that_migrated_in_this_maintenance(
    gate: Gate,
    capsys: pytest.CaptureFixture[str],
    commits: Callable[..., list[str]],
    marker: str,
) -> None:
    migrated = PROMOTED.partition("-")[0]
    gate.mark(marker)
    gate.hold(target=PROMOTED)
    contained = (HELD_REVISION, FAILED_COMMIT, SERVING_COMMIT)

    status, text = admitted(capsys, *commits(*contained), "--run", RUN)

    assert (status, gate.claimed()) == (2, None)
    assert text.startswith(f"The release of {migrated} failed in this maintenance")
    assert admitted(capsys, *commits(*contained, migrated), "--run", RUN) == (0, "")


def test_an_operator_releases_over_a_marker_that_names_no_release(
    gate: Gate, capsys: pytest.CaptureFixture[str], commits: Callable[..., list[str]]
) -> None:
    gate.mark("helper")

    assert admitted(capsys, *commits(SERVING_COMMIT), "--run", RUN) == (0, "")


@pytest.mark.parametrize(
    "options",
    [
        ["--commits"],
        ["--run", RUN, "--commits", "commits"],
        ["--run", RUN + "x"],
        ["--run", RUN[:-1]],
        ["--run", "A" * 40 + "-77-1"],
        ["--automatic", HELD_RELEASE + "0"],
        ["--automatic", HELD_RELEASE[:-1]],
        ["--retry"],
        ["--run", RUN, "--automatic", HELD_RELEASE],
        ["--retry", "--run", RUN],
        ["--run", RUN, "--retry", "--retry"],
    ],
)
def test_admit_refuses_options_it_does_not_know_and_writes_nothing(
    gate: Gate, capsys: pytest.CaptureFixture[str], options: list[str]
) -> None:
    status, _ = admitted(capsys, *options)

    assert status == 2
    assert gate.claimed() is None


def test_a_retry_names_the_run_whose_claim_it_continues() -> None:
    with pytest.raises(ValueError, match="names its run"):
        release_record.Admission(release=HELD_RELEASE, retry=True)


HOLD_ADVICE = (
    "An application served after that dump, so the restore holds mail and scheduled work until "
    "a person lifts the hold ('Restore a backup' in the deployment guide)."
)


def advice_for(tmp_path: Path, session: dict[str, object] | None) -> tuple[Maintenance, str]:
    maintenance = Maintenance(tmp_path / "host")
    maintenance.host.marker.write_text("m", encoding="utf-8")
    if session is not None:
        maintenance.host.state.mkdir()
        maintenance.host.session.write_text(json.dumps(session), encoding="utf-8")
    return maintenance, release_record.recovery(maintenance.host, UNCHANGED)


@pytest.mark.parametrize(
    "session",
    [
        pytest.param(REPLACED, id="written before the evidence existed"),
        pytest.param(REPLACED | {"quiet_since_dump": False}, id="served"),
        pytest.param(REPLACED | {"restoring": True}, id="restoring claim without target"),
        pytest.param(REPLACED | {"quiet_since_dump": "yes"}, id="malformed"),
    ],
)
def test_the_advice_names_the_hold_once_an_application_may_have_served_after_the_dump(
    tmp_path: Path, session: dict[str, object]
) -> None:
    maintenance, printed = advice_for(tmp_path, session)

    assert printed.count("reset_database.py") == 1
    assert maintenance.host.command(f"restore --confirm {ARCHIVE}") in printed
    assert printed.endswith(HOLD_ADVICE)
    assert "None" not in printed


def test_the_advice_after_a_quiet_dump_keeps_its_text(tmp_path: Path) -> None:
    maintenance, printed = advice_for(tmp_path, REPLACED | {"quiet_since_dump": True})

    assert printed == (
        f"The database changed in this maintenance: {maintenance.host.session} names {ARCHIVE}, "
        "which holds the data the previous release served.\n"
        "Release a forward fix, or recover with: "
        f"{maintenance.host.command(f'restore --confirm {ARCHIVE}')}"
    )


def test_the_advice_for_an_unchanged_database_keeps_the_abort(tmp_path: Path) -> None:
    maintenance, printed = advice_for(tmp_path, None)

    assert printed == (
        "The database is unchanged in this maintenance. Recover with: "
        f"{maintenance.host.command('abort')}"
    )


def test_the_released_helper_restores_a_quiet_session_this_checkout_recorded(
    tmp_path: Path,
) -> None:
    root = released_helper(tmp_path / "released")
    maintenance = Maintenance(tmp_path / "host")
    maintenance.release(migrates=True)

    result = run_helper(root, maintenance.state, f"restore --confirm {maintenance.runs[0]}")

    assert result.returncode == 0, result.stderr
    assert (maintenance.state / "served").read_text(encoding="utf-8") == "current"
    assert not maintenance.host.marker.exists()


def test_the_released_helpers_bare_withdrawal_still_refuses_the_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = released_helper(tmp_path / "released")
    maintenance = cli_host(tmp_path, monkeypatch)
    maintenance.release(migrates=False)
    assert release_record.main(["/etc/pyracast/host.json", "admit", "--run", RUN]) == 0
    assert maintenance.host.release_run.read_bytes() == f"{RUN}\n".encode()

    result = run_helper(root, maintenance.state, "abort")

    assert result.returncode == 0, result.stderr
    assert maintenance.host.release_run.read_bytes() == b"withdrawn\n"
    capsys.readouterr()
    assert release_record.main(["/etc/pyracast/host.json", "admit", "--run", RUN, "--retry"]) == 2
    assert capsys.readouterr().err == RETRY_REFUSED
