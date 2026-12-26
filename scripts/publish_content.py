import argparse
import gzip
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_BASE_URL = "https://github.com"
HTTP_TIMEOUT = 20
CMD_TIMEOUT = 60
MAX_MANIFEST_BYTES = 256 * 1024
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class PublishError(Exception):
    pass


def _run(
    exe: str, args: Sequence[str], *, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    path = shutil.which(exe)
    if path is None:
        raise PublishError(f"{exe} not found on PATH")
    return subprocess.run(  # noqa: S603 -- Executable resolved from PATH, arguments controlled.
        [path, *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=CMD_TIMEOUT,
        check=False,
    )


def _fetch_live_manifest(base_url: str, repo: str) -> dict[str, Any] | None:
    url = f"{base_url.rstrip('/')}/{repo}/releases/download/content-live/manifest.json"
    parsed = urllib.parse.urlparse(url)
    allow_local = base_url.startswith("http://127.0.0.1")
    if parsed.scheme != "https" and not (
        allow_local and parsed.scheme == "http" and parsed.hostname == "127.0.0.1"
    ):
        raise PublishError(f"Refused URL scheme or host: {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "pyracast-content-publish/1"})  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:  # noqa: S310
            raw = resp.read(MAX_MANIFEST_BYTES + 1)
    except urllib.error.HTTPError as err:
        code = err.code
        err.close()
        if code == 404:
            return None
        raise PublishError(f"HTTP {code} reading live manifest {url}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as err:
        raise PublishError(f"Network error reading live manifest {url}: {err}") from None
    if len(raw) > MAX_MANIFEST_BYTES:
        raise PublishError("Live manifest exceeds maximum size")
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError as err:
        raise PublishError(f"Invalid live manifest JSON: {err}") from None
    if not isinstance(data, dict):
        raise PublishError("Live manifest must be a JSON object")
    return data


def _pack_tarball(package_dir: Path, tarball: Path) -> tuple[str, int]:
    entries = sorted(
        package_dir.rglob("*"), key=lambda item: item.relative_to(package_dir).as_posix()
    )
    with (
        tarball.open("wb") as raw_out,
        gzip.GzipFile(filename="", mode="wb", fileobj=raw_out, mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as tar,
    ):
        for entry in entries:
            rel = entry.relative_to(package_dir).as_posix()
            info = tar.gettarinfo(entry, arcname=f"./{rel}")
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            info.mtime = 0
            info.mode = 0o755 if entry.is_dir() else 0o644
            if entry.is_file():
                with entry.open("rb") as handle:
                    tar.addfile(info, handle)
            elif entry.is_dir():
                tar.addfile(info)
    data = tarball.read_bytes()
    return hashlib.sha256(data).hexdigest(), len(data)


def _release_exists(repo: str, tag: str) -> bool:
    return _run("gh", ["release", "view", tag, "--repo", repo]).returncode == 0


def _ensure_ok(result: subprocess.CompletedProcess[str], action: str) -> None:
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise PublishError(f"{action} failed (exit {result.returncode}): {detail}")


def _write_pointer_with_retries(
    repo: str,
    commit: str,
    manifest: Path,
    *,
    retries: int,
    retry_delay: float,
) -> None:
    last_error = "no attempts made"
    for attempt in range(1, max(1, retries) + 1):
        if _release_exists(repo, "content-live"):
            res = _run(
                "gh",
                ["release", "upload", "content-live", str(manifest), "--repo", repo, "--clobber"],
            )
        else:
            res = _run(
                "gh",
                [
                    "release",
                    "create",
                    "content-live",
                    str(manifest),
                    "--repo",
                    repo,
                    "--target",
                    commit,
                    "--title",
                    "Content live pointer",
                    "--notes",
                    "Pointer manifest for the latest verified content package.",
                    "--prerelease",
                ],
            )
        if res.returncode == 0:
            return
        last_error = (res.stderr or res.stdout).strip() or f"exit {res.returncode}"
        if attempt < retries and retry_delay > 0:
            time.sleep(retry_delay)
    raise PublishError(
        f"Writing content-live pointer failed after {retries} attempt(s): {last_error}"
    )


def publish(
    package_dir: Path,
    history_dir: Path,
    repo: str,
    commit: str,
    run_number: int,
    *,
    base_url: str = DEFAULT_BASE_URL,
    pointer_retries: int = 3,
    retry_delay: float = 2.0,
) -> int:
    if run_number < 1:
        raise PublishError(f"run_number must be >= 1, got {run_number}")
    if not COMMIT_RE.fullmatch(commit):
        raise PublishError(f"Invalid commit SHA: {commit}")
    if not REPO_RE.fullmatch(repo):
        raise PublishError(f"Invalid repository name: {repo}")

    bundle_path = package_dir / "bundle.json"
    try:
        bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        raise PublishError(f"Unreadable bundle.json: {err}") from None
    schema_version = bundle.get("schemaVersion") if isinstance(bundle, dict) else None
    if type(schema_version) is not int or schema_version < 1:
        raise PublishError("bundle.json has missing or invalid schemaVersion")

    live = _fetch_live_manifest(base_url, repo)
    if live is not None:
        prev_seq = live.get("sequence")
        prev_commit = str(live.get("commit", ""))
        if type(prev_seq) is int and prev_seq > run_number:
            print(f"Skipping: live sequence {prev_seq} is newer than run {run_number}.")
            return 0
        if prev_commit and prev_commit != commit:
            anc = _run(
                "git", ["-C", str(history_dir), "merge-base", "--is-ancestor", commit, prev_commit]
            )
            if anc.returncode == 0:
                print(
                    f"Skipping: commit {commit} is older than live {prev_commit}"
                    f" (sequence {prev_seq})."
                )
                return 0

    seq = run_number
    tag = f"content-{seq}"
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp)
        tarball = stage / f"{tag}.tar.gz"
        sha256, size = _pack_tarball(package_dir, tarball)
        payload = {
            "sequence": seq,
            "schemaVersion": schema_version,
            "commit": commit,
            "sha256": sha256,
            "size": size,
            "publishedAt": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        manifest = stage / "manifest.json"
        manifest.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")

        if _release_exists(repo, tag):
            res = _run("gh", ["release", "upload", tag, str(tarball), "--repo", repo, "--clobber"])
            _ensure_ok(res, f"gh release upload {tag}")
        else:
            res = _run(
                "gh",
                [
                    "release",
                    "create",
                    tag,
                    str(tarball),
                    "--repo",
                    repo,
                    "--target",
                    commit,
                    "--title",
                    f"Content {seq}",
                    "--notes",
                    f"Content package sequence {seq} from {commit}",
                    "--prerelease",
                ],
            )
            _ensure_ok(res, f"gh release create {tag}")

        _write_pointer_with_retries(
            repo, commit, manifest, retries=pointer_retries, retry_delay=retry_delay
        )
    return 0


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pack and publish a verified content package.")
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--history", type=Path, required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--run-number", type=int, required=True)
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--pointer-retries", type=int, default=3)
    parser.add_argument("--retry-delay", type=float, default=2.0)
    opts = parser.parse_args(arguments)
    try:
        return publish(
            opts.package,
            opts.history,
            opts.repo,
            opts.commit,
            opts.run_number,
            base_url=opts.base_url,
            pointer_retries=opts.pointer_retries,
            retry_delay=opts.retry_delay,
        )
    except PublishError as err:
        print(f"publish_content: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
