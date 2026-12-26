import json
import os
import shutil
import stat
import subprocess
import sys
import textwrap
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from deploy import content_sync
from scripts import publish_content

ROOT = Path(__file__).resolve().parents[1]
REPO = "AlmilaAI/pyracast"


class FakeGitHubReleases:
    """Local release store with a fake `gh` binary that mirrors `--clobber` delete-then-upload."""

    def __init__(self, tmp_path: Path) -> None:
        self.store = tmp_path / "releases"
        self.store.mkdir()
        self.cut_file = tmp_path / "cut-pointer-uploads.txt"
        self.bin_dir = tmp_path / "bin"
        self.bin_dir.mkdir()
        self.gh = self.bin_dir / "gh"
        self._write_fake_gh()
        store_ref = self.store

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                prefix = f"/{REPO}/releases/download/"
                if not self.path.startswith(prefix):
                    self.send_response(404)
                    self.end_headers()
                    return
                rel = self.path[len(prefix) :]
                target = store_ref / rel
                if not target.is_file():
                    self.send_response(404)
                    self.end_headers()
                    return
                body = target.read_bytes()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                return

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def _write_fake_gh(self) -> None:
        script = textwrap.dedent(
            f"""\
            #!{sys.executable}
            import shutil, sys
            from pathlib import Path

            store = Path({str(self.store)!r})
            cut_file = Path({str(self.cut_file)!r})
            args = sys.argv[1:]
            if len(args) < 3 or args[0] != "release":
                sys.exit(2)
            cmd, tag = args[1], args[2]
            rel_dir = store / tag
            if cmd == "view":
                sys.exit(0 if rel_dir.is_dir() else 1)
            if cmd == "create":
                if rel_dir.is_dir():
                    print(f"release {{tag}} already exists", file=sys.stderr)
                    sys.exit(1)
                asset = Path(args[3])
                rel_dir.mkdir(parents=True)
                shutil.copy2(asset, rel_dir / asset.name)
                sys.exit(0)
            if cmd == "upload":
                if not rel_dir.is_dir():
                    print(f"release {{tag}} not found", file=sys.stderr)
                    sys.exit(1)
                asset = Path(args[3])
                dest = rel_dir / asset.name
                if "--clobber" in args and dest.exists():
                    dest.unlink()
                if tag == "content-live" and cut_file.exists():
                    remaining = int(cut_file.read_text().strip() or "0")
                    if remaining > 0:
                        cut_file.write_text(str(remaining - 1))
                        print("simulated cut between delete and upload", file=sys.stderr)
                        sys.exit(1)
                shutil.copy2(asset, dest)
                sys.exit(0)
            sys.exit(2)
            """
        )
        self.gh.write_text(script, encoding="utf-8")
        self.gh.chmod(self.gh.stat().st_mode | stat.S_IXUSR)

    def cut_next_pointer_uploads(self, count: int) -> None:
        self.cut_file.write_text(str(count), encoding="utf-8")

    def live_manifest(self) -> dict[str, object] | None:
        path = self.store / "content-live" / "manifest.json"
        if not path.is_file():
            return None
        loaded: dict[str, object] = json.loads(path.read_text(encoding="utf-8"))
        return loaded

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def fake_gh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeGitHubReleases]:
    server = FakeGitHubReleases(tmp_path)
    monkeypatch.setenv("PATH", f"{server.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    try:
        yield server
    finally:
        server.close()


def _init_history(tmp_path: Path) -> tuple[Path, str, str, str]:
    repo = tmp_path / "history"
    repo.mkdir()
    git = shutil.which("git")
    assert git is not None
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }

    def run(*args: str) -> str:
        return subprocess.check_output([git, "-C", str(repo), *args], env=env, text=True).strip()  # noqa: S603

    run("init", "-q")
    shas = []
    for n in (1, 2, 3):
        (repo / "n.txt").write_text(f"{n}\n", encoding="utf-8")
        run("add", "n.txt")
        run("commit", "-q", "-m", f"commit {n}")
        shas.append(run("rev-parse", "HEAD"))
    return repo, shas[0], shas[1], shas[2]


def _make_package(tmp_path: Path, slug: str) -> Path:
    pkg = tmp_path / f"pkg-{slug}"
    pkg.mkdir(parents=True, exist_ok=True)
    bundle = {
        "schemaVersion": 1,
        "version": "content",
        "ruleData": {"rules": {}, "sources": {}},
        "withdrawn": [],
        "articles": [{"meta": {"slug": slug, "path": f"/tr/rehber/{slug}/"}}],
    }
    (pkg / "bundle.json").write_text(json.dumps(bundle), encoding="utf-8")
    return pkg


def test_cut_between_pointer_delete_and_upload_never_blocks_retry_or_next_run(
    tmp_path: Path, fake_gh: FakeGitHubReleases
) -> None:
    history, c1, c2, c3 = _init_history(tmp_path)

    # Run 1 publishes content-1 and content-live pointer.
    assert (
        publish_content.publish(
            _make_package(tmp_path, "v1"),
            history,
            REPO,
            c1,
            1,
            base_url=fake_gh.base_url,
            pointer_retries=2,
            retry_delay=0,
        )
        == 0
    )
    assert fake_gh.live_manifest() is not None
    assert fake_gh.live_manifest()["sequence"] == 1  # type: ignore[index]

    # Run 2 cuts between deleting old manifest.json and uploading the new one (exhausting retries).
    fake_gh.cut_next_pointer_uploads(2)
    with pytest.raises(publish_content.PublishError):
        publish_content.publish(
            _make_package(tmp_path, "v2"),
            history,
            REPO,
            c2,
            2,
            base_url=fake_gh.base_url,
            pointer_retries=2,
            retry_delay=0,
        )
    # Pointer asset is now missing while content-1 and content-2 releases both exist!
    assert fake_gh.live_manifest() is None
    assert (fake_gh.store / "content-2" / "content-2.tar.gz").is_file()

    # A second attempt of run 2 replaces its own content-2 package and heals content-live.
    assert (
        publish_content.publish(
            _make_package(tmp_path, "v2-retry"),
            history,
            REPO,
            c2,
            2,
            base_url=fake_gh.base_url,
            pointer_retries=2,
            retry_delay=0,
        )
        == 0
    )
    assert fake_gh.live_manifest() is not None
    assert fake_gh.live_manifest()["sequence"] == 2  # type: ignore[index]

    # Cut pointer again leaving content-live without manifest.json; next run (3) heals it too,
    # even if its first pointer upload attempt fails transiently and succeeds on retry.
    (fake_gh.store / "content-live" / "manifest.json").unlink()
    fake_gh.cut_next_pointer_uploads(1)
    assert (
        publish_content.publish(
            _make_package(tmp_path, "v3"),
            history,
            REPO,
            c3,
            3,
            base_url=fake_gh.base_url,
            pointer_retries=2,
            retry_delay=0,
        )
        == 0
    )
    manifest = fake_gh.live_manifest()
    assert manifest is not None
    assert manifest["sequence"] == 3
    assert manifest["commit"] == c3

    # Host content_sync can consume the healed package end-to-end.
    root = tmp_path / "host-content"
    assert content_sync.sync(root, f"{fake_gh.base_url}/{REPO}") == 0
    assert os.readlink(root / "current") == "releases/3"

    # An older run number cannot regress the live pointer.
    assert (
        publish_content.publish(
            _make_package(tmp_path, "v2-stale"),
            history,
            REPO,
            c2,
            2,
            base_url=fake_gh.base_url,
            pointer_retries=2,
            retry_delay=0,
        )
        == 0
    )
    assert fake_gh.live_manifest()["sequence"] == 3  # type: ignore[index]


def test_install_release_does_not_download_content_over_the_network() -> None:
    installer = (ROOT / "deploy/install-release.sh").read_text(encoding="utf-8")
    assert "content_sync.py" not in installer
    assert "install -d -o root -g root -m 0755 /var/lib/pyracast/content" in installer
