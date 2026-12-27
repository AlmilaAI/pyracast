import errno
import hashlib
import io
import json
import os
import re
import runpy
import shutil
import socket
import sys
import tarfile
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from deploy import content_sync, host, watchdog

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = "/releases/download/content-live/manifest.json"


def make_bundle(
    slugs: list[str],
    *,
    schema_version: int = 1,
    withdrawn: list[str] | None = None,
    title_suffix: str = "",
) -> dict[str, Any]:
    return {
        "schemaVersion": schema_version,
        "version": "content",
        "ruleData": {"rules": {}, "sources": {}},
        "withdrawn": withdrawn or [],
        "articles": [
            {
                "meta": {
                    "slug": slug,
                    "path": f"/tr/rehber/{slug}/",
                    "market": "TR",
                    "language": "tr",
                    "title": f"Guide {slug}{title_suffix}",
                    "description": "Desc",
                    "published": "2026-12-26",
                    "updated": "2026-12-26",
                    "checked": "2026-12-26",
                    "sources": [],
                },
                "answer": [{"tag": "text", "text": f"Answer {slug}{title_suffix}"}],
                "sections": [],
                "closing": [],
            }
            for slug in slugs
        ],
    }


def make_tarball(
    bundle: dict[str, Any] | bytes | None,
    *,
    extra_files: dict[str, bytes] | None = None,
    symlink_member: tuple[str, str] | None = None,
    bad_path: str | None = None,
) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        if bundle is not None:
            raw = bundle if isinstance(bundle, bytes) else json.dumps(bundle).encode("utf-8")
            info = tarfile.TarInfo("bundle.json")
            info.size = len(raw)
            info.mode = 0o600
            tar.addfile(info, io.BytesIO(raw))
        for name, content in (extra_files or {}).items():
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            entry.mode = 0o600
            tar.addfile(entry, io.BytesIO(content))
        if symlink_member is not None:
            link = tarfile.TarInfo(symlink_member[0])
            link.type = tarfile.SYMTYPE
            link.linkname = symlink_member[1]
            tar.addfile(link)
        if bad_path is not None:
            bad = tarfile.TarInfo(bad_path)
            bad.size = 1
            tar.addfile(bad, io.BytesIO(b"x"))
    return buf.getvalue()


class FakeServer:
    def __init__(self) -> None:
        self.routes: dict[str, tuple[int, bytes]] = {}
        self.indexnow_posts: list[dict[str, Any]] = []
        self.indexnow_status = 200
        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                status, body = server_ref.routes.get(self.path, (404, b"not found"))
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                server_ref.indexnow_posts.append(json.loads(raw.decode("utf-8")))
                self.send_response(server_ref.indexnow_status)
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                return

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def publish(
        self,
        seq: int,
        tarball: bytes,
        *,
        schema_version: int = 1,
        declared_size: int | None = None,
        declared_sha256: str | None = None,
        commit: str | None = None,
    ) -> None:
        sha = declared_sha256 or hashlib.sha256(tarball).hexdigest()
        size = len(tarball) if declared_size is None else declared_size
        manifest = {
            "sequence": seq,
            "schemaVersion": schema_version,
            "commit": commit or f"{seq:040x}",
            "sha256": sha,
            "size": size,
        }
        self.routes[f"/releases/download/content-{seq}/content-{seq}.tar.gz"] = (200, tarball)
        self.routes[MANIFEST] = (
            200,
            json.dumps(manifest).encode("utf-8"),
        )

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def fake_server() -> Iterator[FakeServer]:
    server = FakeServer()
    try:
        yield server
    finally:
        server.close()


def test_supported_schema_version_matches_web_blocks_module() -> None:
    blocks = (ROOT / "web/src/lib/content/blocks.ts").read_text(encoding="utf-8")
    min_match = re.search(r"export const MIN_SCHEMA_VERSION = (\d+)", blocks)
    max_match = re.search(r"export const SCHEMA_VERSION = (\d+)", blocks)
    assert min_match is not None
    assert max_match is not None
    assert int(min_match[1]) == content_sync.MIN_SCHEMA_VERSION
    assert int(max_match[1]) == content_sync.SUPPORTED_SCHEMA_VERSION


@pytest.fixture
def installed_root(tmp_path: Path, fake_server: FakeServer) -> Path:
    root = tmp_path / "content"
    fake_server.publish(1, make_tarball(make_bundle(["kupst-nedir"])))
    assert content_sync.sync(root, fake_server.base_url) == 0
    return root


def read_state(root: Path) -> dict[str, Any]:
    state: dict[str, Any] = json.loads((root / "state.json").read_text(encoding="utf-8"))
    return state


def assert_sync_refused(
    root: Path,
    base_url: str,
    capsys: pytest.CaptureFixture[str],
    message: str,
    *,
    exit_code: int = 1,
    min_free_bytes: int = content_sync.MIN_FREE_BYTES,
) -> None:
    before = read_state(root)
    served = os.readlink(root / "current")

    assert content_sync.sync(root, base_url, min_free_bytes=min_free_bytes) == exit_code

    stderr = capsys.readouterr().err
    assert stderr.startswith(f"content_sync: {message}")
    assert os.readlink(root / "current") == served
    after = read_state(root)
    assert after.pop("last_checked")["at"]
    before.pop("last_checked")
    assert after == {**before, "last_error": stderr.removeprefix("content_sync: ").rstrip()[:240]}


def test_sync_installs_verifies_permissions_notifies_indexnow_and_prunes(
    tmp_path: Path, fake_server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "content"
    deployment = tmp_path / "app"
    (deployment / "deploy").mkdir(parents=True)
    (deployment / "deploy/release.env").write_text(
        "IMAGE=example\nSITE_ADDRESS=pyracast.app\n", encoding="utf-8"
    )
    monkeypatch.setattr(host, "CURRENT_RELEASE", deployment)
    key = "a1b2c3d4e5f6g7h8"
    tb1 = make_tarball(
        make_bundle(["kupst-nedir"]),
        extra_files={"media/demo.webp": b"RIFF", "indexnow-key.txt": key.encode()},
    )
    fake_server.publish(1, tb1)

    rc = content_sync.sync(
        root,
        fake_server.base_url,
        indexnow_endpoint=f"{fake_server.base_url}/indexnow",
    )
    assert rc == 0
    assert os.readlink(root / "current") == "releases/1"
    assert (root / "releases/1").stat().st_mode & 0o777 == 0o755
    assert (root / "releases/1/bundle.json").stat().st_mode & 0o777 == 0o644
    assert (root / "releases/1/media/demo.webp").read_bytes() == b"RIFF"
    assert len(fake_server.indexnow_posts) == 1
    assert fake_server.indexnow_posts[0] == {
        "host": "pyracast.app",
        "key": key,
        "keyLocation": "https://pyracast.app/indexnow-key.txt",
        "urlList": [
            "https://pyracast.app/tr/rehber/",
            "https://pyracast.app/tr/rehber/kupst-nedir/",
        ],
    }

    # Second run at same sequence is a no-op and never re-posts IndexNow.
    assert (
        content_sync.sync(
            root,
            fake_server.base_url,
            site_address="pyracast.app",
            indexnow_endpoint=f"{fake_server.base_url}/indexnow",
        )
        == 0
    )
    assert len(fake_server.indexnow_posts) == 1

    for sequence in range(2, 7):
        fake_server.publish(sequence, make_tarball(make_bundle(["kupst-nedir"])))
        assert content_sync.sync(root, fake_server.base_url) == 0

    assert os.readlink(root / "current") == "releases/6"
    assert sorted(path.name for path in (root / "releases").iterdir()) == ["2", "3", "4", "5", "6"]
    state = read_state(root)
    assert state["sequence"] == state["active_sequence"] == 6


@pytest.mark.parametrize(
    ("body", "message"),
    [
        pytest.param(b"{", "Invalid manifest JSON:", id="broken-json"),
        pytest.param(b"[]", "Manifest must be a JSON object", id="wrong-shape"),
        pytest.param(b'{"sequence": true}', "Manifest fields are missing or invalid", id="fields"),
        pytest.param(b" " * (256 * 1024 + 1), "Response exceeds 262144 bytes", id="too-large"),
    ],
)
def test_damaged_manifest_is_refused(
    installed_root: Path,
    fake_server: FakeServer,
    capsys: pytest.CaptureFixture[str],
    body: bytes,
    message: str,
) -> None:
    fake_server.routes[MANIFEST] = (200, body)
    assert_sync_refused(installed_root, fake_server.base_url, capsys, message)


@pytest.mark.parametrize(
    ("size_delta", "wrong_digest", "message"),
    [
        pytest.param(1, False, "Archive mismatch: size=", id="short-download"),
        pytest.param(-1, False, "Archive exceeded declared or maximum size", id="long-download"),
        pytest.param(0, True, "Archive mismatch: size=", id="wrong-digest"),
    ],
)
def test_archive_must_match_declared_size_and_digest(
    installed_root: Path,
    fake_server: FakeServer,
    capsys: pytest.CaptureFixture[str],
    size_delta: int,
    wrong_digest: bool,
    message: str,
) -> None:
    tarball = make_tarball(make_bundle(["second"]))
    fake_server.publish(
        2,
        tarball,
        declared_size=len(tarball) + size_delta,
        declared_sha256="0" * 64 if wrong_digest else None,
    )
    assert_sync_refused(installed_root, fake_server.base_url, capsys, message)


@pytest.mark.parametrize(
    "status", [404, 503, None], ids=["pointer-absent", "http-error", "offline"]
)
def test_github_unavailable_returns_transient_and_keeps_current(
    installed_root: Path,
    fake_server: FakeServer,
    capsys: pytest.CaptureFixture[str],
    status: int | None,
) -> None:
    if status is None:
        with socket.socket() as offline:
            offline.bind(("127.0.0.1", 0))
            base_url = f"http://127.0.0.1:{offline.getsockname()[1]}"
            assert_sync_refused(
                installed_root, base_url, capsys, "Network error fetching", exit_code=75
            )
    else:
        fake_server.routes[MANIFEST] = (status, b"down")
        assert_sync_refused(
            installed_root, fake_server.base_url, capsys, f"HTTP {status} fetching", exit_code=75
        )


def test_disk_full_refuses_before_extract_and_keeps_current(
    installed_root: Path, fake_server: FakeServer, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_server.publish(2, make_tarball(make_bundle(["kupst-nedir", "two"])))
    assert_sync_refused(
        installed_root,
        fake_server.base_url,
        capsys,
        "Insufficient disk space for content package",
        min_free_bytes=10**18,
    )


def test_older_sequence_cannot_overwrite_newer(tmp_path: Path, fake_server: FakeServer) -> None:
    root = tmp_path / "content"
    fake_server.publish(2, make_tarball(make_bundle(["kupst-nedir"], title_suffix=" v2")))
    assert content_sync.sync(root, fake_server.base_url) == 0

    fake_server.publish(1, make_tarball(make_bundle(["kupst-nedir"], title_suffix=" v1")))
    assert content_sync.sync(root, fake_server.base_url) == 0
    assert os.readlink(root / "current") == "releases/2"


def test_rollback_sticks_past_poll(
    installed_root: Path, fake_server: FakeServer, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_server.publish(2, make_tarball(make_bundle(["kupst-nedir", "extra"])))
    assert content_sync.sync(installed_root, fake_server.base_url) == 0

    assert content_sync.rollback(installed_root) == 0
    assert capsys.readouterr().out == "Rolled back content to sequence 1 (high-water 2)\n"
    assert content_sync.sync(installed_root, fake_server.base_url) == 0
    assert os.readlink(installed_root / "current") == "releases/1"
    state = read_state(installed_root)
    assert state["active_sequence"] == 1
    assert state["sequence"] == 2


@pytest.mark.parametrize("operation", ["sync", "rollback"])
def test_withdrawn_article_cannot_be_served_again(
    installed_root: Path,
    fake_server: FakeServer,
    capsys: pytest.CaptureFixture[str],
    operation: str,
) -> None:
    fake_server.publish(2, make_tarball(make_bundle(["extra"])))
    assert content_sync.sync(installed_root, fake_server.base_url) == 0
    fake_server.publish(3, make_tarball(make_bundle(["kupst-nedir"], withdrawn=["extra"])))
    assert content_sync.sync(installed_root, fake_server.base_url) == 0
    before = read_state(installed_root)
    assert before["withdrawn"] == ["extra"]

    if operation == "sync":
        bundle = make_bundle([])
        bundle["articles"] = [
            {"legacy": True},
            {"meta": {"path": "/tr/rehber/legacy/"}},
            {"meta": {"slug": "extra"}},
        ]
        fake_server.publish(4, make_tarball(bundle))
        assert_sync_refused(
            installed_root,
            fake_server.base_url,
            capsys,
            "Package resurrects withdrawn article(s): extra",
        )
    else:
        assert content_sync.rollback(installed_root, 2) == 1
        assert capsys.readouterr().err == "content_sync: no eligible local release found\n"
        assert read_state(installed_root) == before

    assert os.readlink(installed_root / "current") == "releases/3"
    if operation == "rollback":
        assert content_sync.rollback(installed_root, 1) == 0
        assert os.readlink(installed_root / "current") == "releases/1"
        state = read_state(installed_root)
        assert state["active_sequence"] == 1
        assert state["sequence"] == 3
        assert state["withdrawn"] == ["extra"]


@pytest.mark.parametrize(
    ("release", "sequence", "message"),
    [
        pytest.param("none", None, "no local releases exist", id="fresh-host"),
        pytest.param("current", None, "no eligible local release found", id="only-current"),
        pytest.param("current", 99, "no eligible local release found", id="missing-target"),
        pytest.param("corrupt", 1, "no eligible local release found", id="damaged-target"),
    ],
)
def test_rollback_refuses_when_there_is_no_usable_release(
    tmp_path: Path,
    fake_server: FakeServer,
    capsys: pytest.CaptureFixture[str],
    release: str,
    sequence: int | None,
    message: str,
) -> None:
    root = tmp_path / "content"
    if release != "none":
        fake_server.publish(1, make_tarball(make_bundle(["first"])))
        assert content_sync.sync(root, fake_server.base_url) == 0
    if release == "corrupt":
        fake_server.publish(2, make_tarball(make_bundle(["second"])))
        assert content_sync.sync(root, fake_server.base_url) == 0
        (root / "releases/1/bundle.json").unlink()

    state_path = root / "state.json"
    before = state_path.read_bytes() if state_path.exists() else None

    assert content_sync.rollback(root, sequence) == 1
    assert capsys.readouterr().err == f"content_sync: {message}\n"
    if release == "none":
        assert not (root / "current").is_symlink()
        assert not state_path.exists()
    else:
        assert os.readlink(root / "current") == f"releases/{2 if release == 'corrupt' else 1}"
        assert state_path.read_bytes() == before


@pytest.mark.parametrize(("operation", "status"), [("sync", 0), ("rollback", 1)])
def test_content_commands_yield_to_the_running_sync(
    installed_root: Path,
    fake_server: FakeServer,
    capsys: pytest.CaptureFixture[str],
    operation: str,
    status: int,
) -> None:
    before = (installed_root / "state.json").read_bytes()
    fake_server.publish(2, make_tarball(make_bundle(["second"])))
    with host.open_lock(installed_root / "content.lock") as lock:
        assert host.try_lock(lock)
        if operation == "sync":
            assert content_sync.sync(installed_root, fake_server.base_url) == status
            assert capsys.readouterr().err == ""
        else:
            assert content_sync.rollback(installed_root) == status
            assert capsys.readouterr().err == "content_sync: lock held by another sync\n"
    assert os.readlink(installed_root / "current") == "releases/1"
    assert (installed_root / "state.json").read_bytes() == before


@pytest.mark.parametrize("damage", ["state", "link"])
def test_next_sync_recovers_the_current_release(
    installed_root: Path, fake_server: FakeServer, damage: str
) -> None:
    current = installed_root / "current"
    state_path = installed_root / "state.json"
    if damage == "state":
        state_path.write_text("[]", encoding="utf-8")
        del fake_server.routes["/releases/download/content-1/content-1.tar.gz"]
    else:
        current.unlink()

    assert content_sync.sync(installed_root, fake_server.base_url) == 0
    assert os.readlink(current) == "releases/1"
    assert json.loads((current / "bundle.json").read_text(encoding="utf-8")) == make_bundle(
        ["kupst-nedir"]
    )
    state = read_state(installed_root)
    assert state["sequence"] == state["active_sequence"] == 1
    assert state["last_indexnow"] == (0 if damage == "state" else 1)
    assert "last_error" not in state


def test_the_next_sync_clears_what_a_killed_run_left_behind(
    installed_root: Path, fake_server: FakeServer
) -> None:
    staging = installed_root / "releases/.staging-2-4711"
    staging.mkdir()
    (staging / "bundle.json").write_text("{", encoding="utf-8")
    archive = installed_root / ".tmp/content-2-4711.tar.gz"
    archive.parent.mkdir(exist_ok=True)
    archive.write_bytes(b"half")

    assert content_sync.sync(installed_root, fake_server.base_url) == 0

    assert not staging.exists()
    assert not archive.exists()
    assert os.readlink(installed_root / "current") == "releases/1"


@pytest.mark.parametrize(
    ("args", "status", "message"),
    [
        pytest.param(["sync"], 1, "Refused URL scheme or host", id="unsafe-url"),
        pytest.param(["rollback", "99"], 1, "no eligible local release found", id="missing-target"),
        pytest.param(["rollback", "latest"], 2, "invalid int value", id="invalid-sequence"),
    ],
)
def test_content_command_line_reports_refusals(
    installed_root: Path,
    fake_server: FakeServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    args: list[str],
    status: int,
    message: str,
) -> None:
    script = ROOT / "deploy/content_sync.py"
    base_url = fake_server.base_url.replace("127.0.0.1", "localhost")
    before = read_state(installed_root)
    monkeypatch.setattr(
        sys, "argv", [str(script), "--root", str(installed_root), "--base-url", base_url, *args]
    )
    monkeypatch.setattr(sys, "path", [*sys.path])

    with pytest.raises(SystemExit) as stopped:
        runpy.run_path(str(script), run_name="__main__")

    assert stopped.value.code == status
    stderr = capsys.readouterr().err
    assert message in stderr
    assert os.readlink(installed_root / "current") == "releases/1"
    after = read_state(installed_root)
    if args == ["sync"]:
        assert after.pop("last_checked")["at"]
        before.pop("last_checked")
        assert after.pop("last_error") == f"Refused URL scheme or host: {base_url}{MANIFEST}"
    assert after == before


@pytest.mark.parametrize("version", [1, 2])
def test_current_and_previous_schema_are_served(
    installed_root: Path, fake_server: FakeServer, version: int
) -> None:
    fake_server.publish(
        2,
        make_tarball(make_bundle(["second"], schema_version=version)),
        schema_version=version,
    )

    assert content_sync.sync(installed_root, fake_server.base_url, min_free_bytes=0) == 0
    assert os.readlink(installed_root / "current") == "releases/2"


@pytest.mark.parametrize(
    ("manifest_version", "bundle_version", "message"),
    [
        pytest.param(99, 99, "Unsupported schemaVersion 99", id="future-manifest"),
        pytest.param(1, 99, "Bundle schemaVersion does not match manifest", id="mismatch"),
    ],
)
def test_unknown_schema_is_refused(
    installed_root: Path,
    fake_server: FakeServer,
    capsys: pytest.CaptureFixture[str],
    manifest_version: int,
    bundle_version: int,
    message: str,
) -> None:
    fake_server.publish(
        2,
        make_tarball(make_bundle(["second"], schema_version=bundle_version)),
        schema_version=manifest_version,
    )
    assert_sync_refused(installed_root, fake_server.base_url, capsys, message)


@pytest.mark.parametrize(
    ("bundle", "message"),
    [
        pytest.param(None, "Unreadable bundle.json", id="missing"),
        pytest.param(b"{", "Unreadable bundle.json", id="broken-json"),
        pytest.param(b"[]", "bundle.json must be a JSON object", id="wrong-shape"),
        pytest.param(b"{}", "bundle.json is missing or has invalid required fields", id="fields"),
    ],
)
def test_damaged_bundle_is_refused(
    installed_root: Path,
    fake_server: FakeServer,
    capsys: pytest.CaptureFixture[str],
    bundle: bytes | None,
    message: str,
) -> None:
    fake_server.publish(2, make_tarball(bundle))
    assert_sync_refused(installed_root, fake_server.base_url, capsys, message)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        pytest.param(
            {"symlink_member": ("evil", "/etc/passwd")},
            "Refused non-regular tar member",
            id="symlink",
        ),
        pytest.param({"bad_path": "../escape.txt"}, "Failed extracting archive:", id="outside"),
    ],
)
def test_unsafe_tar_members_are_refused(
    installed_root: Path,
    fake_server: FakeServer,
    capsys: pytest.CaptureFixture[str],
    kwargs: dict[str, Any],
    message: str,
) -> None:
    fake_server.publish(2, make_tarball(make_bundle(["second"]), **kwargs))
    assert_sync_refused(installed_root, fake_server.base_url, capsys, message)


@pytest.mark.parametrize(
    ("file_count", "file_size", "message"),
    [
        pytest.param(500, 1, "Archive exceeds 500 entries", id="too-many-files"),
        pytest.param(
            1, 50 * 1024 * 1024, "Archive exceeded uncompressed size limit", id="expansion"
        ),
    ],
)
def test_archive_limits_keep_serving_the_previous_release(
    installed_root: Path,
    fake_server: FakeServer,
    capsys: pytest.CaptureFixture[str],
    file_count: int,
    file_size: int,
    message: str,
) -> None:
    content = b"x" * file_size
    extra_files = {f"media/{index}.webp": content for index in range(file_count)}
    fake_server.publish(2, make_tarball(make_bundle(["second"]), extra_files=extra_files))
    assert_sync_refused(installed_root, fake_server.base_url, capsys, message)


@pytest.mark.parametrize(
    ("key", "status", "posts"),
    [
        pytest.param(b"short", 200, 0, id="invalid-key"),
        pytest.param(b"\xff", 200, 0, id="unreadable-key"),
        pytest.param(b"valid-key-123", 503, 1, id="notification-unavailable"),
    ],
)
def test_indexnow_failure_keeps_the_new_release_live(
    installed_root: Path,
    fake_server: FakeServer,
    capsys: pytest.CaptureFixture[str],
    key: bytes,
    status: int,
    posts: int,
) -> None:
    fake_server.publish(
        2, make_tarball(make_bundle(["second"]), extra_files={"indexnow-key.txt": key})
    )
    fake_server.indexnow_status = status

    assert (
        content_sync.sync(
            installed_root,
            fake_server.base_url,
            site_address="pyracast.app",
            indexnow_endpoint=f"{fake_server.base_url}/indexnow",
        )
        == 0
    )

    assert os.readlink(installed_root / "current") == "releases/2"
    assert len(fake_server.indexnow_posts) == posts
    stderr = capsys.readouterr().err
    if status == 503:
        assert (
            stderr == "Warning: IndexNow notification failed: HTTP Error 503: Service Unavailable\n"
        )
    else:
        assert stderr == ""
    state = read_state(installed_root)
    assert state["sequence"] == state["active_sequence"] == state["last_indexnow"] == 2
    assert state["last_succeeded"] == state["last_checked"]
    assert "last_error" not in state


def test_watchdog_alerts_when_content_timer_stops_or_checks_go_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reported: list[tuple[str, str, dict[str, Any]]] = []
    monkeypatch.setattr(
        watchdog,
        "report",
        lambda event, severity, **fields: reported.append((event, severity, fields)),
    )
    monkeypatch.setattr(host, "CONTENT_STATE", tmp_path / "state.json")

    class FakeRun:
        def __init__(self, active: str) -> None:
            self.active = active

        def command(self, _cmd: list[str], **_opts: Any) -> Any:
            return type("R", (), {"stdout": f"{self.active}\n"})()

    watchdog.check_content_sync(FakeRun("inactive"))  # type: ignore[arg-type]
    assert reported == [
        ("pyracast_content_sync_unhealthy", "WARNING", {"reason": "timer_inactive"})
    ]

    reported.clear()
    monkeypatch.setattr(host, "minimum_age", lambda _mark: host.CONTENT_SYNC_MAX_AGE_SECONDS + 1)
    watchdog.check_content_sync(FakeRun("active"))  # type: ignore[arg-type]
    assert reported == [("pyracast_content_sync_unhealthy", "WARNING", {"reason": "stale_check"})]

    reported.clear()
    monkeypatch.setattr(host, "minimum_age", lambda _mark: 30.0)
    watchdog.check_content_sync(FakeRun("active"))  # type: ignore[arg-type]
    assert reported == []


def test_disk_full_after_flip_never_deletes_served_folder(
    tmp_path: Path, fake_server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "content"
    fake_server.publish(1, make_tarball(make_bundle(["kupst-nedir"])))
    assert content_sync.sync(root, fake_server.base_url) == 0

    fake_server.publish(2, make_tarball(make_bundle(["kupst-nedir", "second"])))
    real_save = content_sync._save_state

    def enospc_after_flip(r: Path, state: dict[str, Any], *args: Any, **kwargs: Any) -> None:
        if state.get("active_sequence") == 2:
            raise OSError(errno.ENOSPC, "No space left on device")
        real_save(r, state, *args, **kwargs)

    monkeypatch.setattr(content_sync, "_save_state", enospc_after_flip)
    with pytest.raises(OSError, match="No space left on device") as exc_info:
        content_sync.sync(root, fake_server.base_url)
    assert exc_info.value.errno == errno.ENOSPC
    assert os.readlink(root / "current") == "releases/2"
    state_before = json.loads((root / "state.json").read_text(encoding="utf-8"))
    assert state_before["sequence"] == 1

    served = root / "releases/2"
    served_inode = served.stat().st_ino
    bundle_inode = (served / "bundle.json").stat().st_ino

    monkeypatch.setattr(content_sync, "_save_state", real_save)
    deleted: list[Path] = []
    real_rmtree = shutil.rmtree

    def guard_rmtree(path: Any, *args: Any, **kwargs: Any) -> None:
        deleted.append(Path(path))
        real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", guard_rmtree)
    assert content_sync.sync(root, fake_server.base_url) == 0
    assert served not in deleted
    assert served.stat().st_ino == served_inode
    assert (served / "bundle.json").stat().st_ino == bundle_inode
    state_after = json.loads((root / "state.json").read_text(encoding="utf-8"))
    assert state_after["sequence"] == 2
    assert state_after["active_sequence"] == 2


def test_watchdog_warns_when_road_fails_past_bound_despite_recent_attempts(
    tmp_path: Path, fake_server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "content"
    now_uptime = 10_000.0
    boot_id = tmp_path / "boot_id"
    uptime = tmp_path / "uptime"
    boot_id.write_text("boot-a\n", encoding="utf-8")
    uptime.write_text(f"{now_uptime:.2f} 0.00\n", encoding="utf-8")
    monkeypatch.setattr(host, "BOOT_ID", boot_id)
    monkeypatch.setattr(host, "UPTIME", uptime)
    monkeypatch.setattr(host, "CONTENT_STATE", root / "state.json")

    fake_server.publish(1, make_tarball(make_bundle(["kupst-nedir"])))
    assert content_sync.sync(root, fake_server.base_url) == 0

    reported: list[tuple[str, str, dict[str, Any]]] = []
    monkeypatch.setattr(
        watchdog,
        "report",
        lambda event, severity, **fields: reported.append((event, severity, fields)),
    )

    class FakeRun:
        def command(self, _cmd: list[str], **_opts: Any) -> Any:
            return type("R", (), {"stdout": "active\n"})()

    # Road fails for longer than CONTENT_SYNC_MAX_AGE_SECONDS while timer keeps retrying.
    fake_server.routes[MANIFEST] = (503, b"down")
    uptime.write_text(
        f"{now_uptime + host.CONTENT_SYNC_MAX_AGE_SECONDS + 60:.2f} 0.00\n", encoding="utf-8"
    )
    assert content_sync.sync(root, fake_server.base_url) == content_sync.TRANSIENT_EXIT_STATUS

    uptime.write_text(
        f"{now_uptime + host.CONTENT_SYNC_MAX_AGE_SECONDS + 65:.2f} 0.00\n", encoding="utf-8"
    )
    watchdog.check_content_sync(FakeRun())  # type: ignore[arg-type]
    assert reported == [("pyracast_content_sync_unhealthy", "WARNING", {"reason": "stale_check"})]

    # Once the road recovers and sync reaches and understands the pointer, the warning clears.
    reported.clear()
    fake_server.publish(1, make_tarball(make_bundle(["kupst-nedir"])))
    assert content_sync.sync(root, fake_server.base_url) == 0
    watchdog.check_content_sync(FakeRun())  # type: ignore[arg-type]
    assert reported == []
