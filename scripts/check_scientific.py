import hashlib
import os
import platform
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING or __package__:
    from scripts.check_stages import Stage, run_stages
else:
    from check_stages import Stage, run_stages

HDF5_RELEASE = "https://github.com/HDFGroup/hdf5/releases/download/2.2.0/"
LINUX_ARCHIVE = "hdf5-2.2.0-ubuntu-2404_gcc.tar.gz"
LINUX_SHA256 = "efa520a59202830a0d48ac7da1312314507ec1fcc40c744cf7b1c37a5edfaaeb"

SMOKE = """
import h5py
import pandas as pd
import pvlib

assert h5py.version.hdf5_version == "2.2.0", h5py.version.hdf5_version
times = pd.DatetimeIndex(["2026-06-21T12:00:00Z"])
result = pvlib.solarposition.get_solarposition(times, 40, 29)
zenith = float(result["zenith"].iloc[0])
azimuth = float(result["azimuth"].iloc[0])
assert 29.0 < zenith < 29.4, zenith
assert 243.8 < azimuth < 244.3, azimuth
print(f"h5py {h5py.__version__}, HDF5 {h5py.version.hdf5_version}, pvlib {pvlib.__version__}")
print(f"solar position: zenith {zenith:.6f}, azimuth {azimuth:.6f}")
"""


def main() -> int:
    if platform.system() != "Linux":
        raise RuntimeError("Scientific check requires Linux")
    temp_parent = Path(os.environ.get("RUNNER_TEMP", str(Path.home())))
    with tempfile.TemporaryDirectory(prefix="ps", dir=temp_parent) as directory:
        root = Path(directory)
        archive = root / LINUX_ARCHIVE
        urllib.request.urlretrieve(HDF5_RELEASE + LINUX_ARCHIVE, archive)  # noqa: S310 -- fixed HTTPS URL.
        with archive.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != LINUX_SHA256:
                raise RuntimeError("HDF5 archive checksum mismatch")
        with tarfile.open(archive, "r:gz") as source:
            source.extractall(root, filter="data")
        with tarfile.open(root / "hdf5" / "HDF5-2.2.0-Linux.tar.gz", "r:gz") as source:
            source.extractall(root, filter="data")
        hdf5 = root / "HDF5-2.2.0-Linux" / "HDF_Group" / "HDF5" / "2.2.0"
        env = os.environ.copy()
        env["HDF5_DIR"] = str(hdf5)
        env["UV_PROJECT_ENVIRONMENT"] = str(root / "venv")
        env["TEMP"] = env["TMP"] = str(root)
        env["LD_LIBRARY_PATH"] = str(hdf5 / "lib") + os.pathsep + env.get("LD_LIBRARY_PATH", "")
        uv = shutil.which("uv")
        if uv is None:
            raise RuntimeError("uv is required")
        subprocess.run(  # noqa: S603 -- fixed uv arguments.
            [
                uv,
                "sync",
                "--locked",
                "--no-build",
                "--no-dev",
                "--extra",
                "scientific",
            ],
            env=env,
            check=True,
        )
        python = root / "venv" / "bin/python"
        repository = Path(__file__).resolve().parents[1]
        return run_stages(
            [
                Stage("scientific smoke", [str(python), "-c", SMOKE]),
                Stage(
                    "forecast method reference",
                    [str(python), str(repository / "scripts" / "forecast_method_reference.py")],
                ),
            ],
            Path.cwd(),
            env,
        )


if __name__ == "__main__":
    raise SystemExit(main())
