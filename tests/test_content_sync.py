import errno
import hashlib
import io
import json
import os
import re
import shutil
import tarfile
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from deploy import content_sync, host, watchdog

ROOT = Path(__file__).resolve().parents[1]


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
    bundle: dict[str, Any],
    *,
    extra_files: dict[str, bytes] | None = None,
    symlink_member: tuple[str, str] | None = None,
    bad_path: str | None = None,
) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        raw = json.dumps(bundle).encode("utf-8")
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
                self.send_response(200)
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
        self.routes["/releases/download/content-live/manifest.json"] = (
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


def test_sync_installs_verifies_permissions_notifies_indexnow_and_prunes(
    tmp_path: Path, fake_server: FakeServer
) -> None:
    root = tmp_path / "content"
    key = "a1b2c3d4e5f6g7h8"
    tb1 = make_tarball(
        make_bundle(["kupst-nedir"]),
        extra_files={"media/demo.webp": b"RIFF", "indexnow-key.txt": key.encode()},
    )
    fake_server.publish(1, tb1)

    rc = content_sync.sync(
        root,
        fake_server.base_url,
        site_address="pyracast.app",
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


def test_half_download_is_refused_and_keeps_current(
    tmp_path: Path, fake_server: FakeServer
) -> None:
    root = tmp_path / "content"
    fake_server.publish(1, make_tarball(make_bundle(["kupst-nedir"])))
    assert content_sync.sync(root, fake_server.base_url) == 0

    full = make_tarball(make_bundle(["kupst-nedir", "second"]))
    truncated = full[: len(full) // 2]
    fake_server.publish(
        2,
        truncated,
        declared_size=len(full),
        declared_sha256=hashlib.sha256(full).hexdigest(),
    )
    assert content_sync.sync(root, fake_server.base_url) == 1
    assert os.readlink(root / "current") == "releases/1"


def test_github_unavailable_returns_transient_and_keeps_current(
    tmp_path: Path, fake_server: FakeServer
) -> None:
    root = tmp_path / "content"
    fake_server.publish(1, make_tarball(make_bundle(["kupst-nedir"])))
    assert content_sync.sync(root, fake_server.base_url) == 0

    fake_server.routes["/releases/download/content-live/manifest.json"] = (503, b"down")
    assert content_sync.sync(root, fake_server.base_url) == content_sync.TRANSIENT_EXIT_STATUS
    assert os.readlink(root / "current") == "releases/1"
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    assert "last_checked" in state
    assert "503" in state["last_error"]


def test_disk_full_refuses_before_extract_and_keeps_current(
    tmp_path: Path, fake_server: FakeServer
) -> None:
    root = tmp_path / "content"
    fake_server.publish(1, make_tarball(make_bundle(["kupst-nedir"])))
    assert content_sync.sync(root, fake_server.base_url) == 0

    fake_server.publish(2, make_tarball(make_bundle(["kupst-nedir", "two"])))
    assert content_sync.sync(root, fake_server.base_url, min_free_bytes=10**18) == 1
    assert os.readlink(root / "current") == "releases/1"


def test_older_sequence_cannot_overwrite_newer(tmp_path: Path, fake_server: FakeServer) -> None:
    root = tmp_path / "content"
    fake_server.publish(2, make_tarball(make_bundle(["kupst-nedir"], title_suffix=" v2")))
    assert content_sync.sync(root, fake_server.base_url) == 0

    fake_server.publish(1, make_tarball(make_bundle(["kupst-nedir"], title_suffix=" v1")))
    assert content_sync.sync(root, fake_server.base_url) == 0
    assert os.readlink(root / "current") == "releases/2"


def test_rollback_sticks_past_poll_and_withdrawn_stays_withdrawn(
    tmp_path: Path, fake_server: FakeServer
) -> None:
    root = tmp_path / "content"
    fake_server.publish(1, make_tarball(make_bundle(["kupst-nedir"])))
    assert content_sync.sync(root, fake_server.base_url) == 0

    fake_server.publish(2, make_tarball(make_bundle(["kupst-nedir", "extra"])))
    assert content_sync.sync(root, fake_server.base_url) == 0
    assert os.readlink(root / "current") == "releases/2"

    # Roll back from 2 -> 1; next poll seeing manifest 2 must NOT undo rollback.
    assert content_sync.rollback(root) == 0
    assert os.readlink(root / "current") == "releases/1"
    assert content_sync.sync(root, fake_server.base_url) == 0
    assert os.readlink(root / "current") == "releases/1"

    # Sequence 3 withdraws "extra"; sequence 4 trying to resurrect "extra" is refused,
    # and rollback to release 2 (which held "extra") is also refused!
    fake_server.publish(3, make_tarball(make_bundle(["kupst-nedir"], withdrawn=["extra"])))
    assert content_sync.sync(root, fake_server.base_url) == 0
    assert os.readlink(root / "current") == "releases/3"

    fake_server.publish(4, make_tarball(make_bundle(["kupst-nedir", "extra"])))
    assert content_sync.sync(root, fake_server.base_url) == 1
    assert os.readlink(root / "current") == "releases/3"

    assert content_sync.rollback(root, 2) == 1
    assert os.readlink(root / "current") == "releases/3"
    # Rolling back to release 1 (which never contained "extra") still succeeds.
    assert content_sync.rollback(root, 1) == 0
    assert os.readlink(root / "current") == "releases/1"


def test_newer_schema_version_is_refused_without_raising_sequence(
    tmp_path: Path, fake_server: FakeServer
) -> None:
    root = tmp_path / "content"
    fake_server.publish(1, make_tarball(make_bundle(["kupst-nedir"])))
    assert content_sync.sync(root, fake_server.base_url) == 0

    fake_server.publish(
        2, make_tarball(make_bundle(["kupst-nedir"], schema_version=99)), schema_version=99
    )
    assert content_sync.sync(root, fake_server.base_url) == 1
    assert os.readlink(root / "current") == "releases/1"
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    assert state["sequence"] == 1


@pytest.mark.parametrize(
    "kwargs",
    [
        {"symlink_member": ("evil", "/etc/passwd")},
        {"bad_path": "../escape.txt"},
    ],
)
def test_unsafe_tar_members_are_refused(
    tmp_path: Path, fake_server: FakeServer, kwargs: dict[str, Any]
) -> None:
    root = tmp_path / "content"
    fake_server.publish(1, make_tarball(make_bundle(["kupst-nedir"]), **kwargs))
    assert content_sync.sync(root, fake_server.base_url) == 1
    assert not (root / "current").exists()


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
    fake_server.routes["/releases/download/content-live/manifest.json"] = (503, b"down")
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
