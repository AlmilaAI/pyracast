import argparse
import hashlib
import http.client
import os
import re
import signal
import sys
import urllib.request
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

ADDRESS = "https://github.com/AlmilaAI/pyracast/releases/download/chronos-3-small"
FOLDER = Path("/var/lib/pyracast/models")
# The one place that names the file, by its SHA-256.
SETTING = re.compile(r"^ *PYRACAST_CHRONOS_WEIGHTS: /models/([0-9a-f]{64})\.st$", re.M)
ANSWER_SECONDS = 10
MOST_SECONDS = 120
CHUNK_BYTES = 1024 * 1024
# Twice today's file: a wrong upload must not fill the disk that the database shares.
MOST_BYTES = 256 * 1024 * 1024


class FetchError(Exception):
    pass


def holds(path: Path, digest: str) -> bool:
    if not path.is_file():
        return False
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest() == digest


@contextmanager
def time_limit(seconds: float) -> Iterator[None]:
    """For the whole of it: a socket's timeout starts again with every byte that arrives."""

    def give_up(*_: object) -> None:
        raise FetchError(f"it took more than {seconds} s")

    earlier = signal.signal(signal.SIGALRM, give_up)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, earlier)


def download(address: str, target: Path) -> None:
    written = 0
    with (
        urllib.request.urlopen(address, timeout=ANSWER_SECONDS) as answer,  # noqa: S310 -- Fixed address.
        target.open("wb") as file,
    ):
        while chunk := answer.read1(CHUNK_BYTES):
            written += len(chunk)
            if written > MOST_BYTES:
                raise FetchError(f"it is larger than {MOST_BYTES} bytes")
            file.write(chunk)
        file.flush()
        os.fsync(file.fileno())


def fetch(digest: str, address: str, file: Path) -> None:
    part = file.with_name("part")
    try:
        with time_limit(MOST_SECONDS):
            download(address, part)
        if not holds(part, digest):
            raise FetchError("its SHA-256 is another one")
        part.replace(file)
    finally:
        part.unlink(missing_ok=True)


def keep(digest: str, address: str, folder: Path) -> str:
    """The right file is left alone; a missing or wrong one is fetched once."""
    file = folder / f"{digest}.st"
    folder.mkdir(exist_ok=True)
    # The workers read it as their own unprivileged user, whoever put it there with whatever umask.
    folder.chmod(0o755)
    there = holds(file, digest)
    if not there:
        file.unlink(missing_ok=True)
        fetch(digest, f"{address}/{file.name}", file)
    file.chmod(0o644)
    return "are there" if there else "were fetched"


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Keep the weights that the release's Compose file names on the data disk."
    )
    parser.add_argument("compose_file", type=Path)
    options = parser.parse_args(arguments)
    named = SETTING.search(options.compose_file.read_text(encoding="utf-8"))
    if named is None:
        print("The Compose file names no Chronos weights.", file=sys.stderr)
        return 1
    try:
        done = keep(named[1], ADDRESS, FOLDER)
    except (FetchError, OSError, http.client.HTTPException) as error:
        print(f"The Chronos weights {named[1]} could not be fetched: {error}", file=sys.stderr)
        return 1
    print(f"The Chronos weights {named[1]} {done}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
