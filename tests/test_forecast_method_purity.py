import ast
import importlib
import os
import subprocess
import sys
from importlib.resources import files
from pathlib import Path

import pytest

PACKAGE = "pyracast.forecast_method"
CORRECTION = "pyracast.shared_correction"
CLOCK = {
    "datetime.datetime.now",
    "datetime.datetime.today",
    "datetime.datetime.utcnow",
    "datetime.date.today",
}


def _pure_import(module: str, package: str) -> bool:
    return module.split(".")[0] in (sys.stdlib_module_names - {"time"}) | {"numpy"} or any(
        module == allowed or module.startswith(f"{allowed}.") for allowed in {PACKAGE, package}
    )


def _imported_names(tree: ast.AST, package: str = PACKAGE) -> dict[str, str]:
    names = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert _pure_import(alias.name, package), alias.name
                binding = alias.name.split(".")[0]
                names[alias.asname or binding] = alias.name if alias.asname else binding
        elif isinstance(node, ast.ImportFrom):
            assert node.level <= 1, node.level
            module = node.module or ""
            if node.level == 1:
                module = f"{package}.{module}".rstrip(".")
            for alias in node.names:
                qualified = f"{module}.{alias.name}"
                assert _pure_import(qualified, package), qualified
                names[alias.asname or alias.name] = qualified
    return names


def _qualified_name(node: ast.expr, names: dict[str, str]) -> str:
    if isinstance(node, ast.Name):
        return names.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        return f"{_qualified_name(node.value, names)}.{node.attr}"
    return ""


@pytest.mark.parametrize("package", [PACKAGE, CORRECTION])
def test_forecast_calculations_import_only_numerics_and_read_no_clock(package: str) -> None:
    root = Path(importlib.import_module(package).__path__[0])
    for source in root.rglob("*.py"):
        tree = ast.parse(source.read_text("utf-8"), filename=str(source))
        names = _imported_names(tree, package)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                assert _qualified_name(node.func, names) not in CLOCK, (source.name, node.lineno)


@pytest.mark.parametrize("package", [PACKAGE, CORRECTION])
def test_importing_every_calculation_module_loads_no_frameworks(
    package: str, tmp_path: Path
) -> None:
    environment = os.environ.copy()
    environment.pop("PYTHONPATH", None)
    result = subprocess.run(  # noqa: S603 -- fixed source and package names of this module.
        [
            sys.executable,
            "-I",
            "-c",
            """
import importlib
import pkgutil
import sys

package = importlib.import_module(sys.argv[1])
for module in pkgutil.walk_packages(package.__path__, f"{package.__name__}."):
    importlib.import_module(module.name)
print(*sorted({"django", "pandas", "pvlib"} & sys.modules.keys()))
""",
            package,
        ],
        cwd=tmp_path,
        env=environment,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.stdout.strip() == ""


def test_derived_calculations_ship_with_their_license() -> None:
    importlib.import_module(PACKAGE)
    package = files(PACKAGE)
    license_text = package.joinpath("LICENSE-pvlib.txt").read_text(encoding="utf-8")
    assert "Redistribution and use in source and binary forms" in license_text
    for module in ("spa.py", "sun.py", "irradiance.py", "chain.py"):
        source = package.joinpath(module).read_text(encoding="utf-8")
        assert "pvlib 0.16.1" in source.splitlines()[0]
        assert "LICENSE-pvlib.txt" in source.splitlines()[0]


def test_quarter_disaggregation_module_is_pure_and_isolated_from_hourly_method() -> None:
    package = importlib.import_module(PACKAGE)
    root = Path(package.__path__[0])
    quarters_path = root / "quarters.py"
    tree = ast.parse(quarters_path.read_text(encoding="utf-8"), filename=str(quarters_path))
    names = _imported_names(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            assert _qualified_name(node.func, names) not in CLOCK, node.lineno

    for isolated in ("method.py", "open_blend.py", "chain.py"):
        isolated_tree = ast.parse((root / isolated).read_text(encoding="utf-8"), filename=isolated)
        imported = set(_imported_names(isolated_tree).values())
        assert not any(
            target == f"{PACKAGE}.quarters" or target.startswith(f"{PACKAGE}.quarters.")
            for target in imported
        ), (isolated, imported)


FORECAST_RUN_SETUP = """
import importlib
import sys

import django
from django.apps import AppConfig
from django.conf import settings


class Accounts(AppConfig):
    name = "pyracast.accounts"


class HostedWeather(AppConfig):
    name = "pyracast.hosted_weather"


settings.configure(
    USE_TZ=True,
    INSTALLED_APPS=[
        "django.contrib.contenttypes",
        "django.contrib.auth",
        "allauth",
        "allauth.account",
        "allauth.socialaccount",
        "allauth.mfa",
        "__main__.Accounts",
        "__main__.HostedWeather",
        "pyracast.regions",
        "pyracast.connections",
        "pyracast.forecasts",
        "pyracast.plants",
        "pyracast.incidents",
        "pyracast.metering",
        "pyracast.weather_centres",
        "pyracast.method_forecasts",
        "pyracast.notifications",
        "pyracast.change_requests",
        "pyracast.orchestration",
    ],
    MIDDLEWARE=["allauth.account.middleware.AccountMiddleware"],
)
django.setup()
for module in (
    "pyracast.method_forecasts.inputs",
    "pyracast.plants.capacity",
    "pyracast.plants.layout",
    "pyracast.incidents.evidence",
):
    importlib.import_module(module)
unwanted = {
    "django.contrib.admin.models",
    "pyracast.accounts.forms",
    "pyracast.api.serializers",
    "pyracast.method_forecasts.open_stop_runtime",
}
print(*sorted(unwanted & sys.modules.keys()))
"""


def test_the_forecast_method_loads_without_admin_and_http(tmp_path: Path) -> None:
    environment = os.environ.copy()
    environment.pop("DJANGO_SETTINGS_MODULE", None)
    result = subprocess.run(  # noqa: S603 -- fixed source of this module.
        [sys.executable, "-I", "-c", FORECAST_RUN_SETUP],
        cwd=tmp_path,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""
# Run once beside this change.
