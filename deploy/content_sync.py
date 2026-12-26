import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tarfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deploy import host

DEFAULT_BASE_URL = "https://github.com/AlmilaAI/pyracast"
INDEXNOW_ENDPOINT = "https://api.indexnow.org/indexnow"
MIN_SCHEMA_VERSION, SUPPORTED_SCHEMA_VERSION = 1, 1
KEEP_RELEASES, HTTP_TIMEOUT, TRANSIENT_EXIT_STATUS = 5, 20, 75
MAX_MANIFEST_BYTES, MAX_ARCHIVE_BYTES = 256 * 1024, 25 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES, MAX_ARCHIVE_MEMBERS, MIN_FREE_BYTES = (
    50 * 1024 * 1024,
    500,
    64 * 1024 * 1024,
)
SHA256_RE, COMMIT_RE = re.compile(r"^[0-9a-f]{64}$"), re.compile(r"^[0-9a-f]{40}$")
SLUG_RE, KEY_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$"), re.compile(r"^[A-Za-z0-9-]{8,128}$")


class SyncError(Exception):
    def __init__(self, message: str, *, transient: bool = False) -> None:
        super().__init__(message)
        self.transient = transient


def _open(url: str, *, allow_local: bool, **kwargs: Any) -> Any:
    p = urllib.parse.urlparse(url)
    if p.scheme != "https" and not (
        allow_local and p.scheme == "http" and p.hostname == "127.0.0.1"
    ):
        raise SyncError(f"Refused URL scheme or host: {url}")
    headers = {"User-Agent": "pyracast-content-sync/1", **kwargs.pop("headers", {})}
    req = urllib.request.Request(url, headers=headers, **kwargs)  # noqa: S310 -- Checked above.
    try:
        return urllib.request.urlopen(req, timeout=HTTP_TIMEOUT)  # noqa: S310 -- Checked above.
    except urllib.error.HTTPError as err:
        err.close()
        raise


def _fetch(
    url: str, limit: int, *, allow_local: bool, dest: Path | None = None
) -> tuple[bytes, int, str]:
    hasher, total = hashlib.sha256(), 0
    try:
        with _open(url, allow_local=allow_local) as resp:
            if dest is None:
                data: bytes = resp.read(limit + 1)
                if len(data) > limit:
                    raise SyncError(f"Response exceeds {limit} bytes")
                return data, len(data), hashlib.sha256(data).hexdigest()
            with dest.open("wb") as out:
                while chunk := resp.read(65536):
                    total += len(chunk)
                    if total > limit:
                        raise SyncError("Archive exceeded declared or maximum size")
                    hasher.update(chunk)
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
            return b"", total, hasher.hexdigest()
    except urllib.error.HTTPError as err:
        code = err.code
        transient = code in (408, 429) or code >= 500 or (dest is None and code == 404)
        raise SyncError(f"HTTP {code} fetching {url}", transient=transient) from None
    except (urllib.error.URLError, TimeoutError, OSError) as err:
        raise SyncError(f"Network error fetching {url}: {err}", transient=True) from None


def _fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _save_state(
    root: Path,
    state: dict[str, Any],
    *,
    succeeded: bool = False,
    error: str | None = None,
) -> None:
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    mark = {"at": now, "mark": host.clock_mark()}
    state["last_checked"] = mark
    if succeeded:
        state["last_succeeded"] = mark
    state.pop("last_error", None) if error is None else state.update(last_error=error[:240])
    staged = root / f".state.json.next.{os.getpid()}"
    try:
        with os.fdopen(os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as out:
            out.write(json.dumps(state, indent=2, sort_keys=True) + "\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(staged, root / "state.json")
        _fsync_dir(root)
    finally:
        staged.unlink(missing_ok=True)


def _load_state(root: Path) -> dict[str, Any]:
    s: dict[str, Any] = {"sequence": 0, "active_sequence": 0, "withdrawn": [], "last_indexnow": 0}
    try:
        raw = json.loads((root / "state.json").read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            s.update(raw)
    except (OSError, ValueError):
        return s
    for k in ("sequence", "active_sequence", "last_indexnow"):
        s[k] = s[k] if type(s[k]) is int and s[k] >= 0 else 0
    s["withdrawn"] = s["withdrawn"] if isinstance(s["withdrawn"], list) else []
    return s


def _parse_manifest(raw: bytes) -> dict[str, Any]:
    try:
        d = json.loads(raw.decode("utf-8"))
    except ValueError as err:
        raise SyncError(f"Invalid manifest JSON: {err}") from None
    if not isinstance(d, dict):
        raise SyncError("Manifest must be a JSON object")
    seq, schema, size = d.get("sequence"), d.get("schemaVersion"), d.get("size")
    sha, commit = d.get("sha256"), d.get("commit")
    if (
        type(seq) is not int
        or seq < 1
        or type(schema) is not int
        or schema < 1
        or type(size) is not int
        or not (1 <= size <= MAX_ARCHIVE_BYTES)
        or not (isinstance(sha, str) and SHA256_RE.fullmatch(sha))
        or not (isinstance(commit, str) and COMMIT_RE.fullmatch(commit))
    ):
        raise SyncError("Manifest fields are missing or invalid")
    return {"sequence": seq, "schemaVersion": schema, "size": size, "sha256": sha}


def _extract_archive(archive: Path, staging: Path) -> None:
    staging.mkdir(parents=True, exist_ok=True)
    os.chmod(staging, 0o755)  # noqa: S103 -- Non-root web uid 1000 traverses mounted content :ro.
    try:
        with tarfile.open(archive, "r:gz") as tar:
            members = tar.getmembers()
            if len(members) > MAX_ARCHIVE_MEMBERS:
                raise SyncError(f"Archive exceeds {MAX_ARCHIVE_MEMBERS} entries")
            if sum(m.size for m in members if m.isreg()) > MAX_UNCOMPRESSED_BYTES:
                raise SyncError("Archive exceeded uncompressed size limit")
            if any(not (m.isreg() or m.isdir()) for m in members):
                raise SyncError("Refused non-regular tar member")
            tar.extractall(staging, members=members, filter="data")
        for item in staging.rglob("*"):
            os.chmod(item, 0o755 if item.is_dir() else 0o644)
            if item.is_file():
                with item.open("rb") as handle:
                    os.fsync(handle.fileno())
    except (tarfile.TarError, EOFError, OSError) as err:
        raise SyncError(f"Failed extracting archive: {err}") from None


def _read_bundle(directory: Path) -> dict[str, Any]:
    try:
        b: object = json.loads((directory / "bundle.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        raise SyncError(f"Unreadable bundle.json in {directory.name}: {err}") from None
    if not isinstance(b, dict):
        raise SyncError("bundle.json must be a JSON object")
    rules, withdrawn = b.get("ruleData"), b.get("withdrawn", [])
    ok = (
        type(b.get("schemaVersion")) is int
        and isinstance(b.get("articles"), list)
        and isinstance(rules, dict)
        and isinstance(rules.get("rules"), dict)
        and isinstance(rules.get("sources"), dict)
        and isinstance(withdrawn, list)
        and all(isinstance(s, str) and SLUG_RE.fullmatch(s) for s in withdrawn)
    )
    if not ok:
        raise SyncError("bundle.json is missing or has invalid required fields")
    return b


def _index(bundle: dict[str, Any] | None) -> tuple[set[str], dict[str, str]]:
    slugs, hashes = set(), {}
    for art in (bundle or {}).get("articles", []):
        if isinstance(art, dict) and isinstance(meta := art.get("meta"), dict):
            if isinstance(slug := meta.get("slug"), str):
                slugs.add(slug)
            if isinstance(path := meta.get("path"), str):
                hashes[path] = hashlib.sha256(json.dumps(art, sort_keys=True).encode()).hexdigest()
    return slugs, hashes


def _notify_indexnow(
    release_dir: Path, prev: dict[str, Any] | None, cur: dict[str, Any], site: str | None, url: str
) -> None:
    try:
        if not site:
            lines = (host.CURRENT_RELEASE / "deploy/release.env").read_text().splitlines()
            site = next(
                (x.split("=", 1)[1].strip() for x in lines if x.startswith("SITE_ADDRESS=")), None
            )
        key = (release_dir / "indexnow-key.txt").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return
    before, after = _index(prev)[1], _index(cur)[1]
    paths = {p for p, h in after.items() if before.get(p) != h} | (set(before) - set(after))
    if not site or not KEY_RE.fullmatch(key) or not paths:
        return
    body = json.dumps(
        {
            "host": site,
            "key": key,
            "keyLocation": f"https://{site}/indexnow-key.txt",
            "urlList": [f"https://{site}{p}" for p in sorted(paths | {"/tr/rehber/"})],
        }
    ).encode("utf-8")
    try:
        with _open(
            url,
            allow_local=True,
            data=body,
            method="POST",
            headers={"Content-Type": "application/json; charset=utf-8"},
        ):
            return
    except (urllib.error.URLError, TimeoutError, OSError, SyncError) as err:
        print(f"Warning: IndexNow notification failed: {err}", file=sys.stderr)


def _is_served(root: Path, target: Path) -> bool:
    try:
        return target.is_dir() and (root / "current").resolve(strict=True) == target.resolve(
            strict=True
        )
    except OSError:
        return False


def _flip(root: Path, sequence: int) -> None:
    staged = root / f".current.next.{os.getpid()}"
    staged.unlink(missing_ok=True)
    os.symlink(f"releases/{sequence}", staged)
    os.replace(staged, root / "current")
    _fsync_dir(root)


def _remove_leftovers(root: Path) -> None:
    """A killed run skips its own cleaning; the lock keeps this away from a running one."""
    shutil.rmtree(root / ".tmp", ignore_errors=True)
    for staging in (root / "releases").glob(".staging-*"):
        shutil.rmtree(staging, ignore_errors=True)


def sync(
    root: Path,
    base_url: str = DEFAULT_BASE_URL,
    *,
    min_free_bytes: int = MIN_FREE_BYTES,
    site_address: str | None = None,
    indexnow_endpoint: str = INDEXNOW_ENDPOINT,
) -> int:
    releases = root / "releases"
    releases.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o755)  # noqa: S103 -- Non-root web uid 1000 traverses mounted parent :ro.
    os.chmod(releases, 0o755)  # noqa: S103 -- Non-root web uid 1000 traverses releases :ro.
    allow_local, base = base_url.startswith("http://127.0.0.1"), base_url.rstrip("/")

    with host.open_lock(root / "content.lock") as lock:
        if not host.try_lock(lock):
            return 0
        _remove_leftovers(root)
        state = _load_state(root)
        try:
            raw, _, _ = _fetch(
                f"{base}/releases/download/content-live/manifest.json",
                MAX_MANIFEST_BYTES,
                allow_local=allow_local,
            )
            m = _parse_manifest(raw)
            seq = m["sequence"]
            if seq < state["sequence"] or (
                seq == state["sequence"] and (root / "current/bundle.json").is_file()
            ):
                _save_state(root, state, succeeded=True)
                return 0
            target = releases / str(seq)
            if _is_served(root, target):
                bundle = _read_bundle(target)
                withdrawn = sorted(set(state["withdrawn"]) | set(bundle.get("withdrawn", [])))
                state.update(sequence=seq, active_sequence=seq, withdrawn=withdrawn)
                _save_state(root, state, succeeded=True)
                return 0
            if not (MIN_SCHEMA_VERSION <= m["schemaVersion"] <= SUPPORTED_SCHEMA_VERSION):
                raise SyncError(f"Unsupported schemaVersion {m['schemaVersion']}")
            if shutil.disk_usage(root).free < max(min_free_bytes, m["size"] * 4):
                raise SyncError("Insufficient disk space for content package")

            (root / ".tmp").mkdir(parents=True, exist_ok=True)
            archive = root / ".tmp" / f"content-{seq}-{os.getpid()}.tar.gz"
            staging = releases / f".staging-{seq}-{os.getpid()}"
            try:
                _, size, digest = _fetch(
                    f"{base}/releases/download/content-{seq}/content-{seq}.tar.gz",
                    m["size"],
                    allow_local=allow_local,
                    dest=archive,
                )
                if size != m["size"] or digest != m["sha256"]:
                    raise SyncError(f"Archive mismatch: size={size}, sha256={digest}")
                _extract_archive(archive, staging)
                bundle = _read_bundle(staging)
                if bundle["schemaVersion"] != m["schemaVersion"]:
                    raise SyncError("Bundle schemaVersion does not match manifest")
                withdrawn = sorted(set(state["withdrawn"]) | set(bundle.get("withdrawn", [])))
                if revived := sorted(_index(bundle)[0] & set(withdrawn)):
                    raise SyncError(
                        f"Package resurrects withdrawn article(s): {', '.join(revived)}"
                    )
                try:
                    previous = _read_bundle((root / "current").resolve(strict=True))
                except (OSError, SyncError):
                    previous = None
                shutil.rmtree(target, ignore_errors=True)
                _fsync_dir(staging)
                os.replace(staging, target)
                _fsync_dir(releases)
                _flip(root, seq)
                state.update(sequence=seq, active_sequence=seq, withdrawn=withdrawn)
                _save_state(root, state, succeeded=True)
                dirs = sorted(
                    (int(e.name), e) for e in releases.iterdir() if e.is_dir() and e.name.isdigit()
                )
                for old_path in {path for _, path in dirs[:-KEEP_RELEASES]} - {target}:
                    shutil.rmtree(old_path, ignore_errors=True)
            finally:
                archive.unlink(missing_ok=True)
                shutil.rmtree(staging, ignore_errors=True)

            if state["last_indexnow"] < seq:
                _notify_indexnow(target, previous, bundle, site_address, indexnow_endpoint)
                state["last_indexnow"] = seq
                _save_state(root, state, succeeded=True)
            return 0
        except SyncError as err:
            print(f"content_sync: {err}", file=sys.stderr)
            _save_state(root, state, error=str(err))
            return TRANSIENT_EXIT_STATUS if err.transient else 1


def rollback(root: Path, target_sequence: int | None = None) -> int:
    releases = root / "releases"
    if not releases.is_dir():
        print("content_sync: no local releases exist", file=sys.stderr)
        return 1
    with host.open_lock(root / "content.lock") as lock:
        if not host.try_lock(lock):
            print("content_sync: lock held by another sync", file=sys.stderr)
            return 1
        state = _load_state(root)
        active, withdrawn = state["active_sequence"], set(state["withdrawn"])
        dirs = sorted(
            (int(e.name), e) for e in releases.iterdir() if e.is_dir() and e.name.isdigit()
        )
        candidates = (
            [target_sequence]
            if target_sequence is not None
            else [s for s, _ in reversed(dirs) if s < active]
        )
        for seq in candidates:
            if not (release_dir := releases / str(seq)).is_dir():
                continue
            try:
                bundle = _read_bundle(release_dir)
            except SyncError:
                continue
            if MIN_SCHEMA_VERSION <= bundle["schemaVersion"] <= SUPPORTED_SCHEMA_VERSION and not (
                _index(bundle)[0] & withdrawn
            ):
                _flip(root, seq)
                state.update(active_sequence=seq, sequence=max(state["sequence"], active))
                _save_state(root, state)
                print(f"Rolled back content to sequence {seq} (high-water {state['sequence']})")
                return 0
        print("content_sync: no eligible local release found", file=sys.stderr)
        return 1


def main(arguments: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Synchronize verified content bundles to disk.")
    p.add_argument("--root", type=Path, default=host.CONTENT_ROOT)
    p.add_argument("--base-url", default=DEFAULT_BASE_URL)
    p.add_argument("--site-address", default=None)
    p.add_argument("--indexnow-url", default=INDEXNOW_ENDPOINT)
    sub = p.add_subparsers(dest="command")
    sub.add_parser("sync")
    sub.add_parser("rollback").add_argument("sequence", nargs="?", type=int, default=None)
    opts = p.parse_args(arguments)
    if opts.command == "rollback":
        return rollback(opts.root, opts.sequence)
    return sync(
        opts.root,
        opts.base_url,
        site_address=opts.site_address,
        indexnow_endpoint=opts.indexnow_url,
    )


if __name__ == "__main__":
    raise SystemExit(main())
