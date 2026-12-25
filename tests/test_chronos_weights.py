import hashlib
import stat
import threading
import time
from collections.abc import Iterator
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

from deploy import chronos_weights

CONTENT = b"the right weights"
DIGEST = hashlib.sha256(CONTENT).hexdigest()
COMPOSE = Path(chronos_weights.__file__).with_name("compose.yaml")


class Source:
    """Where a release fetches the file from: what it holds and what was asked of it."""

    def __init__(self) -> None:
        self.content = CONTENT
        self.never_ends_its_head = False
        self.asked: list[str] = []
        source = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                source.asked.append(self.path)
                self.send_response(200)
                if source.never_ends_its_head:
                    self._add_to_the_head_until_given_up()
                    return
                self.send_header("Content-Length", str(len(source.content)))
                self.end_headers()
                self.wfile.write(source.content)

            def _add_to_the_head_until_given_up(self) -> None:
                with suppress(ConnectionError):
                    for number in range(90):
                        self.send_header(f"X-{number}", "more")
                        self.flush_headers()
                        time.sleep(0.05)

            def log_message(self, *arguments: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)


@pytest.fixture
def source(monkeypatch: pytest.MonkeyPatch) -> Iterator[Source]:
    source = Source()
    thread = threading.Thread(target=source.server.serve_forever)
    thread.start()
    address = f"http://127.0.0.1:{source.server.server_port}/weights"
    monkeypatch.setattr(chronos_weights, "ADDRESS", address)
    try:
        yield source
    finally:
        source.server.shutdown()
        thread.join()
        source.server.server_close()


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "models"
    monkeypatch.setattr(chronos_weights, "FOLDER", folder)
    return folder


@pytest.fixture
def compose(tmp_path: Path) -> str:
    path = tmp_path / "compose.yaml"
    path.write_text(f"    PYRACAST_CHRONOS_WEIGHTS: /models/{DIGEST}.st\n", encoding="utf-8")
    return str(path)


def test_a_missing_file_is_fetched_once_and_readable_for_the_workers(
    source: Source, folder: Path, compose: str
) -> None:
    assert chronos_weights.main([compose]) == 0
    assert chronos_weights.main([compose]) == 0

    file = folder / f"{DIGEST}.st"
    assert list(folder.iterdir()) == [file]
    assert file.read_bytes() == CONTENT
    assert stat.S_IMODE(file.stat().st_mode) == 0o644
    assert stat.S_IMODE(folder.stat().st_mode) == 0o755
    assert source.asked == [f"/weights/{DIGEST}.st"]


def test_a_damaged_file_is_replaced_and_that_of_another_release_kept(
    source: Source, folder: Path, compose: str
) -> None:
    folder.mkdir()
    (folder / f"{DIGEST}.st").write_bytes(CONTENT[:-1])
    (folder / "earlier.st").write_bytes(b"earlier")

    assert chronos_weights.main([compose]) == 0

    assert {file.name: file.read_bytes() for file in folder.iterdir()} == {
        f"{DIGEST}.st": CONTENT,
        "earlier.st": b"earlier",
    }


def test_a_file_with_another_digest_is_refused(
    source: Source, folder: Path, compose: str, capsys: pytest.CaptureFixture[str]
) -> None:
    source.content = b"other weights"

    assert chronos_weights.main([compose]) == 1

    assert list(folder.iterdir()) == []
    assert capsys.readouterr().err == (
        f"The Chronos weights {DIGEST} could not be fetched: its SHA-256 is another one\n"
    )


def test_a_download_that_takes_too_long_is_given_up(
    source: Source,
    folder: Path,
    compose: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source.never_ends_its_head = True
    monkeypatch.setattr(chronos_weights, "MOST_SECONDS", 0.2)

    assert chronos_weights.main([compose]) == 1

    assert list(folder.iterdir()) == []
    assert "it took more than 0.2 s" in capsys.readouterr().err


def test_a_file_that_is_too_large_is_given_up(
    source: Source,
    folder: Path,
    compose: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(chronos_weights, "MOST_BYTES", len(CONTENT) - 1)

    assert chronos_weights.main([compose]) == 1

    assert list(folder.iterdir()) == []
    assert f"it is larger than {len(CONTENT) - 1} bytes" in capsys.readouterr().err


def test_a_right_file_put_there_by_hand_becomes_readable_for_the_workers(
    source: Source, folder: Path, compose: str
) -> None:
    folder.mkdir(mode=0o700)
    file = folder / f"{DIGEST}.st"
    file.write_bytes(CONTENT)
    file.chmod(0o600)

    assert chronos_weights.main([compose]) == 0

    assert stat.S_IMODE(file.stat().st_mode) == 0o644
    assert stat.S_IMODE(folder.stat().st_mode) == 0o755
    assert source.asked == []


def test_a_source_that_cannot_be_reached_leaves_nothing_behind(
    source: Source, folder: Path, compose: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(chronos_weights, "ADDRESS", "http://127.0.0.1:1")

    assert chronos_weights.main([compose]) == 1

    assert list(folder.iterdir()) == []


def test_a_release_that_names_no_file_fetches_none(
    source: Source, folder: Path, tmp_path: Path
) -> None:
    path = tmp_path / "other.yaml"
    path.write_text("services: {}\n", encoding="utf-8")

    assert chronos_weights.main([str(path)]) == 1

    assert source.asked == []
    assert not folder.exists()


def test_the_workers_read_the_file_that_a_release_fetches() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    services = yaml.safe_load(text)["services"]
    named = chronos_weights.SETTING.search(text)
    assert named is not None

    mounted = {
        name for name, service in services.items() if "/models" in str(service.get("volumes"))
    }

    assert mounted == {"worker", "background"}
    for name in mounted:
        assert services[name]["environment"]["PYRACAST_CHRONOS_WEIGHTS"] == (
            f"/models/{named[1]}.st"
        )
        assert services[name]["volumes"] == [
            f"${{DATA_ROOT:-{chronos_weights.FOLDER.parent}}}/{chronos_weights.FOLDER.name}"
            ":/models:ro"
        ]
