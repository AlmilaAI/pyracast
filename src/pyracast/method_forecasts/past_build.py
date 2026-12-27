import logging
import sys
from hashlib import sha256
from importlib.metadata import distribution
from pathlib import Path
from zoneinfo import TZPATH


def calculation_build() -> bytes:
    digest = sha256(sys.version.encode())
    root = Path(__file__).resolve().parents[1]

    def add(name: str, path: Path) -> None:
        digest.update(name.encode() + b"\0")
        digest.update(sha256(path.read_bytes()).digest())

    for path in sorted(root.rglob("*")):
        if path.suffix in (".py", ".npz"):
            add(str(path.relative_to(root)), path)
    for name in ("numpy", "astral", "tzdata"):
        package = distribution(name)
        digest.update(package.version.encode())
        if not package.files:
            raise ValueError(name)
        for file in sorted(package.files, key=str):
            if file.suffix != ".pyc" and ".." not in file.parts:
                add(str(file), Path(str(file.locate())))
    for base in TZPATH:
        path = Path(base) / "Europe/Istanbul"
        if path.is_file():
            add("Europe/Istanbul", path)
            break
    return digest.digest()


try:
    BUILD = calculation_build()
except OSError, ImportError, ValueError:
    logging.getLogger(__name__).exception("forecast_build_unavailable")
    BUILD = b""
