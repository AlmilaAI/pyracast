import hashlib
import platform
import shutil
import subprocess
import urllib.request
from collections.abc import Sequence
from pathlib import Path
from zipfile import ZipFile

import pytest

from scripts import check_scientific


@pytest.mark.parametrize(
    ("sync", "smoke", "reference"),
    [(0, 0, 0), (0, 3, 4), (0, 0, 4), (7, 0, 0)],
    ids=["clean", "both-fail", "reference-fails", "sync-fails"],
)
def test_scientific_check_runs_both_validations_after_successful_sync(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    sync: int,
    smoke: int,
    reference: int,
) -> None:
    archive = tmp_path / "hdf5.zip"
    inner = tmp_path / "inner.zip"
    with ZipFile(inner, "w") as source:
        source.writestr("HDF5-2.2.0-win64/bin/library", b"")
    with ZipFile(archive, "w") as source:
        source.write(inner, "hdf5/HDF5-2.2.0-win64.zip")

    def retrieve(url: str, destination: Path) -> None:
        destination.write_bytes(archive.read_bytes())

    commands: list[list[str]] = []

    def run(
        argv: Sequence[str], *, check: bool = False, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        code = (sync, smoke, reference)[len(commands)]
        commands.append(list(argv))
        result: subprocess.CompletedProcess[str] = subprocess.CompletedProcess(argv, code)
        if check:
            result.check_returncode()
        return result

    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(
        check_scientific, "WINDOWS_SHA256", hashlib.sha256(archive.read_bytes()).hexdigest()
    )
    monkeypatch.setattr(shutil, "which", lambda name: "uv")
    monkeypatch.setattr(urllib.request, "urlretrieve", retrieve)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    summary = tmp_path / "scientific-summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    try:
        result = check_scientific.main()
    except subprocess.CalledProcessError as error:
        result = error.returncode

    assert commands[0][:2] == ["uv", "sync"]
    assert result == (sync or smoke or reference)
    if sync:
        assert len(commands) == 1
        return
    repository = Path(check_scientific.__file__).resolve().parents[1]
    assert commands[1][1:] == ["-c", check_scientific.SMOKE, str(repository)]
    assert commands[2:] == [
        [commands[1][0], str(repository / "scripts" / "forecast_method_reference.py")]
    ]
    failures = [
        name
        for name, code in (("scientific smoke", smoke), ("forecast method reference", reference))
        if code
    ]
    if failures:
        assert f"Failed stages: {', '.join(failures)}" in summary.read_text(encoding="utf-8")
    else:
        assert not summary.exists()
