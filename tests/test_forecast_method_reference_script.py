import hashlib
import io
import json
import platform
import shutil
import subprocess
import tarfile
import urllib.request
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType

import numpy as np
import pytest

from scripts import check_scientific, forecast_method_reference
from scripts.forecast_method_reference import LayoutCheck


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
    archive = tmp_path / "hdf5.tar.gz"
    inner = tmp_path / "HDF5-2.2.0-Linux.tar.gz"
    with tarfile.open(inner, "w:gz") as source:
        entry = tarfile.TarInfo("HDF5-2.2.0-Linux/HDF_Group/HDF5/2.2.0/lib/library")
        source.addfile(entry, io.BytesIO(b""))
    with tarfile.open(archive, "w:gz") as source:
        source.add(inner, arcname="hdf5/HDF5-2.2.0-Linux.tar.gz")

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

    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        check_scientific, "LINUX_SHA256", hashlib.sha256(archive.read_bytes()).hexdigest()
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
    assert commands[1][1:] == ["-c", check_scientific.SMOKE]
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


@pytest.mark.parametrize(
    ("actual", "expected"),
    [
        pytest.param([90.0, 10.0], [np.nan, 10.0], id="value-where-the-reference-is-missing"),
        pytest.param([np.nan, 10.0], [90.0, 10.0], id="missing-where-the-reference-has-a-value"),
        pytest.param([0.0, 20.0], [0.0, 10.0], id="other-direction"),
        pytest.param([0.0], [0.0, 0.0], id="other-shape"),
    ],
)
def test_the_azimuth_check_refuses_another_direction_or_missingness(
    actual: list[float], expected: list[float]
) -> None:
    with pytest.raises(AssertionError):
        forecast_method_reference._compare_azimuth(np.array(actual), np.array(expected), "azimuth")


def test_the_azimuth_check_treats_both_sides_of_north_as_one_direction() -> None:
    forecast_method_reference._compare_azimuth(
        np.array([359.9999999, np.nan, 180.0]), np.array([0.0, np.nan, 180.0]), "azimuth"
    )


def test_the_golden_check_refuses_a_reference_field_the_fixture_does_not_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = json.loads(forecast_method_reference.GOLDEN.read_text("utf-8"))["chain"][0]
    plant = {"power_mw": case["power_mw"], "clear_mw": case["clear_mw"]}
    sky = {field: case["sub"][field] for field in forecast_method_reference.SKY_FIELDS}
    array = {field: case["sub"][field] for field in forecast_method_reference.ARRAY_FIELDS}
    extra = {**sky, **plant, "poa_global": case["clear_mw"]}

    def golden_only(*args: object) -> LayoutCheck:
        return LayoutCheck(extra, [array], {}, [None])

    monkeypatch.setattr(forecast_method_reference, "_check_layout", golden_only)

    with pytest.raises(AssertionError, match="golden fields changed"):
        forecast_method_reference._check_chain(ModuleType("pvlib"), case)


def test_scientific_check_refuses_non_linux_platforms(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform, "system", lambda: "Darwin")

    with pytest.raises(RuntimeError, match="Scientific check requires Linux"):
        check_scientific.main()


def test_reference_main_checks_every_section_of_the_golden_fixture(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    golden = json.loads(forecast_method_reference.GOLDEN.read_text("utf-8"))

    class FakePvlib(ModuleType):
        __version__ = "0.0-test"

    fake_pvlib = FakePvlib("pvlib")
    seen: dict[str, int] = {"position": 0, "daylight": 0, "chain": 0, "layout_golden": 0}

    def check_position(pvlib: ModuleType, case: dict[str, object]) -> None:
        assert pvlib is fake_pvlib
        seen["position"] += 1

    def check_daylight(pvlib: ModuleType, case: dict[str, object]) -> None:
        assert pvlib is fake_pvlib
        seen["daylight"] += 1

    def check_chain(pvlib: ModuleType, case: dict[str, object]) -> dict[str, int]:
        assert pvlib is fake_pvlib
        seen["chain"] += 1
        return {"backtracking": 0, "without backtracking": 1}

    def check_layout_golden(
        pvlib: ModuleType, chain_cases: list[dict[str, object]], layout_golden: dict[str, object]
    ) -> None:
        assert pvlib is fake_pvlib
        assert len(chain_cases) == len(golden["chain"])
        assert "layouts" in layout_golden
        seen["layout_golden"] += 1

    monkeypatch.setattr(forecast_method_reference, "import_module", lambda name: fake_pvlib)
    monkeypatch.setattr(forecast_method_reference, "_check_position", check_position)
    monkeypatch.setattr(forecast_method_reference, "_check_daylight", check_daylight)
    monkeypatch.setattr(forecast_method_reference, "_check_chain", check_chain)
    sites: list[str] = []
    monkeypatch.setattr(
        forecast_method_reference, "_dual_year", lambda pvlib, name, site: sites.append(name)
    )
    monkeypatch.setattr(forecast_method_reference, "_check_layout_golden", check_layout_golden)

    forecast_method_reference.main()

    assert sites == ["Konya", "Istanbul"]
    assert seen == {
        "position": len(golden["solar_position"]),
        "daylight": len(golden["daylight"]),
        "chain": len(golden["chain"]),
        "layout_golden": 1,
    }
    assert "pvlib 0.0-test" in capsys.readouterr().out


def test_reference_layouts_include_three_face_roof_and_check_layout_golden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    golden = json.loads(forecast_method_reference.GOLDEN.read_text("utf-8"))
    case = golden["chain"][0]
    layouts = forecast_method_reference._layouts(case)

    for required in (
        "fixed semi-integrated roof",
        "east-west pair",
        "three-face roof",
        "custom single-axis tracker",
    ):
        assert required in layouts

    three_face = layouts["three-face roof"]
    assert len(three_face) == 3
    assert [array.dc_share for array in three_face] == [0.333334, 0.333333, 0.333333]
    assert all((array.u_c, array.u_v) == (20.0, 0.0) for array in three_face)

    layout_golden = json.loads(forecast_method_reference.LAYOUT_GOLDEN.read_text("utf-8"))
    first = layout_golden["layouts"][0]
    drifted = {
        **layout_golden,
        "layouts": [
            {
                **first,
                "power_mw": [
                    [v + 1e-3 if v is not None else v for v in row] for row in first["power_mw"]
                ],
            },
            *layout_golden["layouts"][1:],
        ],
    }

    def fake_check_layout(*args: object) -> LayoutCheck:
        return LayoutCheck(
            {
                "power_mw": np.array(first["power_mw"], dtype=float),
                "clear_mw": np.array(first["clear_mw"], dtype=float),
            },
            [],
            {
                "power_mw": np.array(first["power_mw"], dtype=float),
                "clear_mw": np.array(first["clear_mw"], dtype=float),
            },
            [],
        )

    monkeypatch.setattr(forecast_method_reference, "_check_layout", fake_check_layout)
    with pytest.raises(AssertionError):
        forecast_method_reference._check_layout_golden(
            ModuleType("pvlib"), golden["chain"], drifted
        )
