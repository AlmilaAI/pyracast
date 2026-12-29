"""The hash of what calculates a forecast: another past belongs to other code."""

import ast
import json
import logging
import sys
from collections.abc import Iterator, Mapping
from hashlib import sha256
from importlib.metadata import distribution
from pathlib import Path
from zoneinfo import TZPATH

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

from pyracast.log_redact import format_error_summary, summarize_error

_ROOT = Path(__file__).resolve().parents[1]
_ENTRIES = ("method_forecasts/kept_past.py", "method_forecasts/past_preparation.py")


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
    required = {_ROOT / entry for entry in _ENTRIES}
    waiting = set(required)
    found = set(_ROOT.rglob("*.npz"))
    while waiting:
        path = waiting.pop()
        if path in found:
            continue
        if path not in required and not path.is_file():
            continue
        found.add(path)
        waiting.update(_imported(path))
    return found


def _runtime_settings() -> bytes:
    """Effective Django timezone settings that govern datetime interpretation."""
    databases = settings.DATABASES
    if not isinstance(databases, Mapping):
        raise ValueError("Invalid runtime database settings")
    default_db = databases["default"]
    if not isinstance(default_db, Mapping):
        raise ValueError("Invalid runtime database settings")
    time_zone = settings.TIME_ZONE
    use_tz = settings.USE_TZ
    db_time_zone = default_db.get("TIME_ZONE")
    if (
        not isinstance(time_zone, str)
        or not isinstance(use_tz, bool)
        or (db_time_zone is not None and not isinstance(db_time_zone, str))
    ):
        raise ValueError("Invalid runtime timezone settings")
    return json.dumps(
        {
            "DATABASE_TIME_ZONE": db_time_zone,
            "TIME_ZONE": time_zone,
            "USE_TZ": use_tz,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()


def calculation_build() -> bytes:
    digest = sha256(sys.version.encode())
    digest.update(b"\0settings\0")
    digest.update(_runtime_settings())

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
    except (
        OSError,
        ImportError,
        SyntaxError,
        ValueError,
        KeyError,
        TypeError,
        ImproperlyConfigured,
    ) as error:
        logging.getLogger(__name__).error(
            "forecast_build_unavailable %s", format_error_summary(summarize_error(error))
        )
        return b""


BUILD = known_build()
