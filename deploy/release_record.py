import dataclasses
import json
import os
import re
import subprocess
import sys
from collections.abc import Collection
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deploy import reset_database
from deploy.reset_database import (
    RELEASE_NAME,
    RUN,
    BrokerEvidence,
    HelperStep,
    Host,
    Record,
    Session,
)

# The installer prints the name into a shell command: no whitespace, quotes, NUL or dot segments.
OBJECT = re.compile(r"postgres(?:/[A-Za-z0-9_.-]+)+\.dump")
PRERELEASE = "-prerelease-"
# The reset helper's marker is uuid4().hex; the installer's is {"revision", "started_at"}.
HELPER_MARKER = re.compile(r"[0-9a-f]{32}")
REVISION = re.compile(r"[0-9a-f]{40}")
# The Release job ends without an error on this status: production already contains the release.
OVERTAKEN = 4
RETRY_REFUSED = (
    "This maintenance is not this release's: an operator acted on it after the first try. The "
    "automatic retry changed nothing; release again by hand when the operator is done."
)


@dataclasses.dataclass(frozen=True)
class Admission:
    # The directory name of an automatic release; None for one an operator started.
    release: str | None = None
    run: str | None = None
    retry: bool = False
    commits: Path | None = None

    def __post_init__(self) -> None:
        if self.retry and self.run is None:
            raise ValueError("A retry names its run.")


def valid_object(value: object) -> str | None:
    if not isinstance(value, str) or not OBJECT.fullmatch(value):
        return None
    if any(part in {".", ".."} for part in value.split("/")):
        return None
    return value


def dumped_backup(record: Path) -> tuple[str, dict[str, int]] | None:
    try:
        data = json.loads(record.read_text(encoding="utf-8"))
        name = valid_object(data["object"])
        counts = {str(table): int(count) for table, count in data["counts"].items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    if name is None or PRERELEASE not in name:
        return None
    return name, counts


def held_session(host: Host) -> Session | None:
    session = reset_database.current_session(host)
    if session is not None and valid_object(session.object) is None:
        raise ValueError("it names no valid archive object")
    return session


def installer_revision(marker: str) -> str | None:
    try:
        record = json.loads(marker)
    except ValueError:
        return None
    if not isinstance(record, dict) or not isinstance(record.get("started_at"), str):
        return None
    revision = record.get("revision")
    return revision if isinstance(revision, str) and REVISION.fullmatch(revision) else None


def readable_session(host: Host) -> Session | None:
    # current_session reads a session path that is not a file as no session.
    if host.marker.exists() and os.path.lexists(host.session) and not host.session.is_file():
        raise ValueError(f"{host.session} is not a file")
    session = held_session(host)
    if session is None:
        return None
    releases = host.release.resolve().parent

    def release_directory(name: object) -> bool:
        return (
            isinstance(name, str)
            and bool(RELEASE_NAME.fullmatch(name))
            and (releases / name).is_dir()
        )

    if not (
        isinstance(session.marker, str)
        and type(session.replaced) is bool
        and type(session.restoring) is bool
        and type(session.quiet_since_dump) is bool
        and release_directory(session.release)
        and (session.target is None or release_directory(session.target))
    ):
        raise ValueError("the session does not name a database of a release directory")
    return session


def valid_session(host: Host) -> Session | None:
    session = readable_session(host)
    if session is not None and session.replaced is not True:
        raise ValueError("the session does not name a replaced database of a release directory")
    return session


def discard(host: Host, name: str) -> None:
    archive = reset_database.archive_path(host, name)
    for path in (archive, archive.with_suffix(".partial"), reset_database.record_path(host, name)):
        path.unlink(missing_ok=True)


def named_by_session(host: Host, name: str) -> bool:
    # A session that cannot be read may still name the dump, so it keeps it.
    try:
        session = held_session(host)
    except (OSError, ValueError, TypeError):
        return True
    return session is not None and session.object == name


def discard_unnamed(host: Host) -> int:
    try:
        session = held_session(host)
    except (OSError, ValueError, TypeError) as error:
        print(
            f"The maintenance session {host.session} cannot be read ({error}); "
            "no pre-release file was removed.",
            file=sys.stderr,
        )
        return 1
    named = (
        set()
        if session is None
        else {
            reset_database.archive_path(host, session.object),
            reset_database.record_path(host, session.object),
        }
    )
    removed = [path for path in sorted(host.state.glob(f"*{PRERELEASE}*")) if path not in named]
    for path in removed:
        path.unlink()
    print(f"Removed {len(removed)} pre-release files no session names from {host.state}.")
    return 0


def counted_record(host: Host, name: str, dumped: dict[str, int]) -> Record:
    archive = reset_database.archive_path(host, name)
    counts = reset_database.verify_archive(host, archive)
    reset_database.require_equal_counts(dumped, counts, "Dumped and restored")
    if not counts.get("django_migrations"):
        raise ValueError(f"{name} holds no applied migration, so no release could serve it again.")
    return Record(object=name, sha256=reset_database.file_sha256(archive), counts=counts)


def record_session(host: Host, record: Path, target: str) -> Session:
    """Before a release changes the database, the session names what the previous release served.

    A session that holds the marker keeps its object, and this run's dump goes. Without one the
    database is unchanged in this maintenance: this run's dump, kept on the host by backup.py and
    counted by a throwaway restore, holds it, so recovery needs neither the bucket nor a token.
    Either way the session names the release directory target, whose migration comes next.
    """
    session = held_session(host)
    dumped = dumped_backup(record)
    if session is not None:
        if dumped is not None and dumped[0] != session.object:
            discard(host, dumped[0])
        recorded = dataclasses.replace(session, replaced=True, target=target)
        if recorded != session:
            reset_database.save_session(host, recorded)
        return recorded
    if dumped is None:
        raise ValueError(f"{record} names no valid pre-release object")
    name, counts = dumped
    try:
        reset_database.save_record(host, counted_record(host, name, counts))
        recorded = Session(
            marker=reset_database.marker_identity(host),
            object=name,
            release=host.release_name,
            replaced=True,
            target=target,
            # The installer stopped every writer before this dump, and serving clears it.
            quiet_since_dump=True,
        )
        reset_database.save_session(host, recorded)
    except BaseException:
        if not named_by_session(host, name):
            discard(host, name)
        raise
    return recorded


def end(host: Host) -> int:
    if host.marker.exists():
        print(f"{host.marker} exists: a maintenance is open; nothing was removed.", file=sys.stderr)
        return 1
    removed = sorted(host.state.glob(f"*{PRERELEASE}*"))
    for path in removed:
        path.unlink()
    host.session.unlink(missing_ok=True)
    print(f"Removed {len(removed)} pre-release files and the ended session from {host.state}.")
    return 0


def admission_host(config: Path) -> Host:
    # admit reads the marker and the session at their fixed paths and no setting of the
    # configuration: a missing unrelated setting must not turn a restore's 2 or the hold's 3 into 1.
    return Host(config=config, release=Path("/opt/pyracast/current"), bucket="", runtime_version="")


def restoring_session(host: Host) -> Session | None:
    # An unreadable session is left to discard, which refuses it before the maintenance begins.
    try:
        session = held_session(host)
    except (OSError, ValueError, TypeError):
        return None
    return session if session is not None and session.restoring else None


def own_maintenance(host: Host) -> bool:
    """The marker and session are as the run's admitted first try left them, or gone."""
    try:
        marker = host.marker.read_text(encoding="utf-8")
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return False
    if installer_revision(marker) is None and not HELPER_MARKER.fullmatch(marker.strip()):
        return False
    try:
        readable_session(host)
    except (OSError, ValueError, TypeError):
        return False
    return True


def refused(text: str) -> int:
    print(text, file=sys.stderr)
    return 2


def retry_verdict(host: Host, run: str) -> int | None:
    """0 admitted, 2 refused, None when the retry is judged as a first try."""
    unreadable = (
        f"The release run claim {host.release_run} cannot be read as a run's; the automatic "
        "retry changed nothing. Release again by hand."
    )
    try:
        claim = reset_database.read_release_run(host)
    except (OSError, ValueError):
        return refused(unreadable)
    # Another run's claim leaves this a first try; a withdrawal naming no run cannot tell whose.
    if claim is None or claim.run not in (run, None):
        return None
    if not claim.withdrawn and own_maintenance(host):
        return 0
    return refused(RETRY_REFUSED)


def release_commit(name: str) -> str:
    return name.partition("-")[0]


def contained_commits(path: Path) -> frozenset[str]:
    commits = frozenset(path.read_text(encoding="utf-8").split())
    if not commits or not all(REVISION.fullmatch(commit) for commit in commits):
        raise ValueError(f"{path} does not list commits")
    return commits


def serving_verdict(host: Host, admission: Admission, commits: Collection[str]) -> int | None:
    """None when the release may replace the commit that serves, or none serves yet."""
    if not os.path.lexists(host.release):
        return None
    serving = host.release_name
    if RELEASE_NAME.fullmatch(serving) is None:
        return refused(f"{host.release} names no release ({serving}); nothing was changed.")
    commit = release_commit(serving)
    if commit in commits:
        # The serving images themselves are only checked. Another build of the serving commit is
        # installed by an operator, or by a retry that completes what its first try began.
        if (
            admission.release is None
            or admission.release == serving
            or release_commit(admission.release) != commit
            or admission.retry
            or host.marker.exists()
        ):
            return None
        print(f"Production already runs {commit}; nothing was changed.", file=sys.stderr)
        return OVERTAKEN
    print(
        f"Production runs {commit}, which this release does not contain; nothing was changed.",
        file=sys.stderr,
    )
    return OVERTAKEN


def failed_releases(host: Host) -> list[str]:
    """The commits whose release failed in this maintenance: the one that began it, as its marker
    says, and the last that went on to migrate, as the session says."""
    try:
        began = installer_revision(host.marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    try:
        session = held_session(host)
    except (OSError, ValueError, TypeError):
        session = None
    target = None if session is None else session.target
    migrated = release_commit(target) if isinstance(target, str) else None
    return [commit for commit in (began, migrated) if commit is not None]


def failed_release_verdict(host: Host, commits: Collection[str]) -> int | None:
    # A failed release may have migrated the database, so only a release that contains it follows.
    missing = next((commit for commit in failed_releases(host) if commit not in commits), None)
    if missing is None:
        return None
    return refused(
        f"The release of {missing} failed in this maintenance and this release does not contain "
        "it; nothing was changed. Release the newest commit of main."
    )


def admit(host: Host, admission: Admission) -> int:
    """The installer's one gate under the release lock: 0 admitted, 2 refused, 3 held, 4 overtaken.

    A first try that is admitted claims the maintenance for its run; only a retry of that run
    passes a marker the hold would keep an automatic release from.
    """
    if host.frozen.exists():
        print("Release recovery is handling the frozen database. Retry shortly.", file=sys.stderr)
        return 75
    session = restoring_session(host)
    if session is not None:
        recovery = reset_database.next_step_text(
            host, session, lambda command: f"Run {command} again first."
        )
        return refused(
            "An interrupted restore holds this maintenance; a release now would start on a partly "
            f"restored database. {recovery} Nothing was changed."
        )
    commits = None
    if admission.commits is not None:
        try:
            commits = contained_commits(admission.commits)
        except (OSError, ValueError) as error:
            return refused(f"The commits of this release cannot be read ({error}).")
        overtaken = serving_verdict(host, admission, commits)
        if overtaken is not None:
            return overtaken
    if admission.retry and admission.run is not None:
        verdict = retry_verdict(host, admission.run)
        if verdict is not None:
            return verdict
    if admission.release is not None and host.marker.exists():
        print(
            f"Release {release_commit(admission.release)} was not installed: production is blocked "
            f"by an earlier release or a reset session ({host.marker}). Nothing was changed. "
            "Recover it as the release log of that attempt says, then dispatch Release or re-run "
            "this run.",
            file=sys.stderr,
        )
        return 3
    if commits is not None:
        verdict = failed_release_verdict(host, commits)
        if verdict is not None:
            return verdict
    if admission.run is not None:
        try:
            reset_database.claim_release_run(host, admission.run)
        except (OSError, subprocess.CalledProcessError):
            print(
                f"The release run claim {host.release_run} could not be written; the release did "
                "not start.",
                file=sys.stderr,
            )
            return 1
    return 0


def recovery(host: Host, broker: BrokerEvidence) -> str:
    try:
        session = held_session(host)
    except (OSError, ValueError, TypeError) as error:
        return (
            f"The maintenance session {host.session} cannot be read ({error}); the recovery "
            "helper accepts no command while the marker exists and that file cannot be read."
        )
    step = reset_database.next_step(host, session, broker)
    if not isinstance(step, HelperStep):
        return step.text
    command = host.command(step.arguments)
    if session is None or not session.database_changed:
        return f"The database is unchanged in this maintenance. Recover with: {command}"
    advice = restore_advice(host, session, command)
    if session.quiet_since_dump is True:
        return advice
    return f"{advice}\n{HOLD_ADVICE}"


def restore_advice(host: Host, session: Session, command: str) -> str:
    # admit refuses every release while a restore is interrupted, so only its restore is named.
    if session.restoring:
        return (
            f"An interrupted restore of {session.object} holds this maintenance, so no release is "
            f"accepted. Recover with: {command}"
        )
    return (
        f"The database changed in this maintenance: {host.session} names {session.object}, "
        f"which holds the data the previous release served.\nRelease a forward fix, or recover "
        f"with: {command}"
    )


HOLD_ADVICE = (
    "An application served after that dump, so the restore holds mail and scheduled work until "
    "a person lifts the hold ('Restore a backup' in the deployment guide)."
)


def serving(host: Host) -> int:
    try:
        reset_database.mark_served(host)
    except Exception as error:
        print(
            f"The session {host.session} could not record that the release serves: "
            f"{reset_database.describe(error)}",
            file=sys.stderr,
        )
        return 1
    return 0


def _admission(options: list[str]) -> Admission | None:
    commits = None
    if options[:1] == ["--commits"] and len(options) > 1:
        commits, options = Path(options[1]), options[2:]
    release = None
    if options[:1] == ["--automatic"] and len(options) > 1 and RELEASE_NAME.fullmatch(options[1]):
        release, options = options[1], options[2:]
    match options:
        case []:
            return Admission(release=release, commits=commits)
        case ["--run", run] if RUN.fullmatch(run):
            return Admission(release=release, run=run, commits=commits)
        case ["--run", run, "--retry"] if RUN.fullmatch(run):
            return Admission(release=release, run=run, retry=True, commits=commits)
    return None


def _command(arguments: list[str]) -> tuple[str, str, list[str]] | None:
    match arguments:
        case [config, "record", record, target] if RELEASE_NAME.fullmatch(target):
            return config, "record", [record, target]
        case [config, "end" | "discard" | "serving" as action]:
            return config, action, []
        case [config, "admit", *options]:
            return config, "admit", options
    return None


def main(arguments: list[str] | None = None) -> int:
    command = _command(sys.argv[1:] if arguments is None else arguments)
    if command is None:
        return 2
    config, action, values = command
    if action == "admit":
        admission = _admission(values)
        return 2 if admission is None else admit(admission_host(Path(config)), admission)
    try:
        host = reset_database.load_host(Path(config))
    except Exception as error:
        print(f"Cannot read the host configuration {config}: {error!r}", file=sys.stderr)
        return 1
    if action == "end":
        return end(host)
    if action == "discard":
        return discard_unnamed(host)
    if action == "serving":
        return serving(host)
    try:
        session = record_session(host, Path(values[0]), values[1])
    except Exception as error:
        print(
            f"The recovery point was not recorded in {host.session}: "
            f"{reset_database.describe(error)}",
            file=sys.stderr,
        )
        return 1
    print(f"Recovery point of this maintenance: {session.object} in {host.session}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
