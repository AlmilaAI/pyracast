import hashlib
import io
import json
import os
import shutil
import subprocess
import time
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ISTANBUL = ZoneInfo("Europe/Istanbul")
WINDOW = 7
CATCH_UP = 7
CHECKPOINT = Path("gazette.json")
WRITE_TITLE = "Gazette coverage"
UPLOAD_STEP = "Preserve complete and pending dates even on failure"


@dataclass
class Receipt:
    editions: set[int] = field(default_factory=set)
    links: set[str] = field(default_factory=set)
    checked: date | None = None
    attempted: date | None = None

    def observe(self, editions: set[int], links: set[str]) -> None:
        if editions - self.editions or links - self.links:
            self.checked = None
        self.editions.update(editions)
        self.links.update(links)


def window(today: date) -> list[date]:
    return [today - timedelta(days=i) for i in range(WINDOW)]


def scan_dates(today: date, history: dict[date, Receipt]) -> list[date]:
    recent = window(today)
    if history:
        last = max(history)
        if last > today:
            raise ValueError(f"future checkpoint {last}")
        for offset in range(1, (today - last).days):
            missed = last + timedelta(days=offset)
            print(f"WARNING: no checkpoint on {missed}")
            history.setdefault(missed, Receipt())
    for day in recent:
        history.setdefault(day, Receipt())
    overdue = sorted(
        (d for d in history if d < recent[-1] and not history[d].checked),
        key=lambda d: (history[d].attempted or date.min, d),
    )
    return recent + overdue[:CATCH_UP]


def save(today: date, history: dict[date, Receipt]) -> None:
    days = {
        str(day): {
            "editions": sorted(entry.editions),
            "links": sorted(entry.links),
            "checked": entry.checked,
            "attempted": entry.attempted,
        }
        for day, entry in history.items()
        if day in window(today) or not entry.checked
    }
    data = {"name": artifact_name(), "date": today, "days": days}
    temp = CHECKPOINT.with_suffix(".tmp")
    temp.write_text(json.dumps(data, default=str, sort_keys=True), encoding="utf-8")
    temp.replace(CHECKPOINT)


def artifact_name() -> str:
    return f"gazette-{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"


def decode(raw: bytes, name: str) -> dict[date, Receipt]:
    data = json.loads(raw)
    last = date.fromisoformat(data["date"])
    history = {}
    for key, row in data["days"].items():
        day = date.fromisoformat(key)
        editions, links = row["editions"], row["links"]
        checked = None if row["checked"] is None else date.fromisoformat(row["checked"])
        tried = None if row["attempted"] is None else date.fromisoformat(row["attempted"])
        if (
            day > last
            or not isinstance(editions, list)
            or not all(type(n) is int and n > 0 for n in editions)
            or not isinstance(links, list)
            or not all(isinstance(link, str) and link.startswith("https://") for link in links)
            or (tried and not day <= tried <= last)
            or (checked and not (tried and day < checked <= tried))
        ):
            raise ValueError(f"invalid receipt for {day}")
        history[day] = Receipt(set(editions), set(links), checked, tried)
    if data["name"] != name or set(window(last)) - history.keys():
        raise ValueError(f"incomplete or mismatched checkpoint {name}")
    return history


def api(path: str) -> bytes:
    if not (gh := shutil.which("gh")):
        raise FileNotFoundError("gh not found on PATH")
    return subprocess.check_output(  # noqa: S603 -- fixed gh command, no shell
        [gh, "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/{path}"],
        timeout=20,
    )


def download(artifact: dict[str, Any]) -> dict[date, Receipt]:
    name = artifact["name"]
    if artifact["expired"]:
        raise ValueError(f"expired checkpoint {name}")
    raw = api(f"artifacts/{artifact['id']}/zip")
    if artifact["digest"] != "sha256:" + hashlib.sha256(raw).hexdigest():
        raise ValueError(f"damaged checkpoint {name}")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        return decode(archive.read(CHECKPOINT.name), name)


def check_missing_uploads(run: dict[str, Any], after: int) -> None:
    run_id = run["id"]
    if run["conclusion"] == "success":
        raise ValueError(f"missing checkpoint from run {run_id}")
    # A red watch can still have a successful upload. Losing it requires recovery.
    data = json.loads(api(f"runs/{run_id}/jobs?filter=all&per_page=100"))
    if data["total_count"] > len(data["jobs"]):
        raise ValueError(f"incomplete job history for run {run_id}")
    for job in data["jobs"]:
        attempt = job["run_attempt"]
        if after < attempt <= run["run_attempt"] and any(
            step["name"] == UPLOAD_STEP and step["conclusion"] == "success" for step in job["steps"]
        ):
            raise ValueError(f"missing checkpoint gazette-{run_id}-{attempt}")
    print(f"WARNING: no upload from run {run_id} attempt {run['run_attempt']}")


def run_checkpoint(run: dict[str, Any]) -> dict[str, Any] | None:
    run_id = run["id"]
    artifacts = json.loads(api(f"runs/{run_id}/artifacts?per_page=100"))["artifacts"]
    by_name: dict[str, dict[str, Any]] = {artifact["name"]: artifact for artifact in artifacts}
    for attempt in range(run["run_attempt"], 0, -1):
        if artifact := by_name.get(f"gazette-{run_id}-{attempt}"):
            if attempt < run["run_attempt"]:
                check_missing_uploads(run, attempt)
            return artifact
    check_missing_uploads(run, 0)
    return None


def bootstrap(runs: list[dict[str, Any]]) -> dict[date, Receipt]:
    if len(runs) >= 100 or not any(r["display_title"] == "Market rules watch" for r in runs):
        raise ValueError("no checkpoint in available run history")
    starts = [r["created_at"] for r in runs if r["display_title"] == WRITE_TITLE]
    if not starts:
        return {}
    first = datetime.fromisoformat(min(starts)).astimezone(ISTANBUL).date()
    print(f"WARNING: scanning the missed startup window from {window(first)[-1]}")
    return {day: Receipt() for day in window(first)}


def restore(*, dry_run: bool) -> dict[date, Receipt]:
    path = "workflows/market-rules-watch.yml/runs?branch=main&status=completed&per_page=100"
    completed = json.loads(api(path))["workflow_runs"]
    deadline = time.monotonic() + 45
    current = os.environ["GITHUB_RUN_ID"]
    runs = [run for run in completed if str(run["id"]) != current]
    # An active rerun hides its completed attempts from the completed-runs list.
    attempt = int(os.environ["GITHUB_RUN_ATTEMPT"])
    if not dry_run and attempt > 1:
        previous = json.loads(api(f"runs/{current}/attempts/{attempt - 1}"))
        if str(previous["id"]) != current or previous["run_attempt"] != attempt - 1:
            raise ValueError(f"mismatched prior attempt for run {current}")
        runs.append(previous)
    latest = None
    for run in sorted(runs, key=lambda r: r["updated_at"], reverse=True):
        run_id = str(run["id"])
        if run["display_title"] != WRITE_TITLE:
            continue
        # A rerun can update the run long after its last upload.
        if latest and run["updated_at"] < latest["created_at"]:
            break
        if time.monotonic() >= deadline:
            raise TimeoutError(f"checkpoint lookup at run {run_id}")
        artifact = run_checkpoint(run)
        if artifact is None:
            continue
        if not latest or (artifact["created_at"], artifact["id"]) > (
            latest["created_at"],
            latest["id"],
        ):
            latest = artifact
    if latest:
        return download(latest)
    return bootstrap(runs)
