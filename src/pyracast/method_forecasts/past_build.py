"""The hash of what calculates a forecast: another past belongs to other code."""

import ast
import logging
import sys
from collections.abc import Iterator
from hashlib import sha256
from importlib.metadata import distribution
from pathlib import Path
from zoneinfo import TZPATH

from pyracast.log_redact import format_error_summary, summarize_error

_ROOT = Path(__file__).resolve().parents[1]
# The settings are read through Django, which no import shows.
_ENTRIES = ("settings.py", "method_forecasts/kept_past.py", "method_forecasts/past_preparation.py")


def _module_files(name: str) -> Iterator[Path]:
    """Importing a module runs the packages around it too."""
    path = _ROOT
    for part in name.split(".")[1:]:
        yield path / "__init__.py"
        yield path / f"{part}.py"
        path /= part
    yield path / "__init__.py"


def _imported(path: Path) -> Iterator[Path]:
    package = (_ROOT.name, *path.relative_to(_ROOT).parent.parts)
    for node in ast.walk(ast.parse(path.read_bytes())):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            around = package[: len(package) - node.level + 1] if node.level else ()
            source = ".".join((*around, *([node.module] if node.module else ())))
            names = [f"{source}.{alias.name}" for alias in node.names]
        for name in names:
            if name.partition(".")[0] == _ROOT.name:
                yield from _module_files(name)


def calculation_files() -> set[Path]:
    """Every module that the calculation can reach, so that a change of a screen alone keeps the
    pasts, and every file of what was learnt."""
    waiting = {_ROOT / entry for entry in _ENTRIES}
    found = set(_ROOT.rglob("*.npz"))
    while waiting:
        path = waiting.pop()
        if path not in found and path.is_file():
            found.add(path)
            waiting.update(_imported(path))
    return found


def calculation_build() -> bytes:
    digest = sha256(sys.version.encode())

    def add(name: str, path: Path) -> None:
        digest.update(name.encode() + b"\0")
        digest.update(sha256(path.read_bytes()).digest())

    for path in sorted(calculation_files()):
        add(str(path.relative_to(_ROOT)), path)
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
    return digest.digest()


def known_build() -> bytes:
    """Empty where it cannot be read, which leaves every past unused."""
    try:
        return calculation_build()
    except (OSError, ImportError, SyntaxError, ValueError) as error:
        logging.getLogger(__name__).error(
            "forecast_build_unavailable %s", format_error_summary(summarize_error(error))
        )
        return b""


BUILD = known_build()
