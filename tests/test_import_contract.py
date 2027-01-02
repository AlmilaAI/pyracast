import ast
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from importlib.util import resolve_name
from pathlib import Path
from sys import stdlib_module_names

import pytest

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "pyracast"

# Lower layers never import higher ones; the allowlists below only shrink.
LAYERS: tuple[tuple[str, ...], ...] = (
    (
        "brand",
        "collection_window",
        "contact_details",
        "eic",
        "energy",
        "error_cost",
        "event_details",
        "forecast_method",
        "intervals",
        "irradiance",
        "languages",
        "local_time",
        "log_context",
        "log_lines",
        "log_redact",
        "outage_engine",
        "provider_readings",
        "provider_retry",
        "settlement_calendar",
        "shared_correction",
        "shutdown",
        "solar",
        "update_clock",
        "xlsx",
    ),
    (
        "background",
        "db",
        "encryption",
        "environment",
        "errors",
        "health",
        "json_transforms",
        "migration_history",
        "schema_catalog",
        "schema_objects",
        "slow_statements",
        "stored_data",
    ),
    ("epias", "mail", "maintenance", "openmeteo", "outbound"),
    ("accounts",),
    ("regions",),
    ("dispatcher_state",),
    ("plants",),
    ("deletion_record", "operator_commands"),
    ("hosted_weather", "incidents", "metering"),
    ("links", "market_rules", "weather_centres"),
    ("method_forecasts",),
    ("change_requests", "notifications", "outreach"),
    ("trash", "plant_reset", "purge_warning", "retention", "erasure", "workspace_deletion"),
    ("orchestration",),
    ("http",),
    ("platform_admin",),
    ("project",),
)
PURE = LAYERS[0]
FRAMEWORKS = ("django", "rest_framework", "dramatiq", "httpx", "allauth")
HTTP_MODULES = (
    "api",
    "views",
    "serializers",
    "urls",
    "auth_urls",
    "middleware",
    "headless",
    "proxy",
)
PROJECT_MODULES = {"settings", "urls", "wsgi", "cli", "production"}

# Each entry is an import against the layer order that is not resolved yet, with its reason.
BACK_EDGES: dict[tuple[str, str], str] = {
    (
        "accounts.invitations",
        "notifications.recipients",
    ): "a typed address that joins is matched to its member in the same transaction",
    (
        "accounts.account_mail",
        "notifications.formats",
    ): "account mail shows moments and offsets with the forecast mail formats",
    (
        "accounts.operations",
        "notifications.recipients",
    ): "member removal and administrator change call notifications explicitly",
    ("accounts.session_tag", "api.errors"): "the changed-session answer reuses the API error body",
    (
        "accounts.social_views",
        "platform_admin.navigation",
    ): "a provider sign-in keeps a console return checked by the console's own validator",
    ("plants.incident_forecasts", "incidents.evidence"): "plant analytics read incidents",
    ("plants.incident_forecasts", "incidents.models"): "plant analytics read incidents",
    ("plants.incident_policy", "incidents.evidence"): "plant analytics read incidents",
    (
        "plants.approval",
        "metering.official_subscriptions",
    ): "approval reopens verified plan subscriptions",
    ("plants.measurements", "incidents.evidence"): "plant analytics read metering and incidents",
    ("plants.measurements", "metering.meter_periods"): (
        "plant analytics read metering and incidents"
    ),
    ("plants.measurements", "metering.models"): "plant analytics read metering and incidents",
    ("plants.operations", "metering.models"): "plant configuration schedules metering",
    ("plants.operations", "metering.scheduler"): "plant configuration schedules metering",
    ("plants.production", "metering.models"): "plant analytics read metering and incidents",
}

# Each entry is a pyracast import deferred by a function or lazy syntax, with its reason.
DEFERRED_IMPORTS: dict[tuple[str, str], str] = {
    (
        "accounts.invitations",
        "notifications.recipients",
    ): "a typed address that joins is matched to its member in the same transaction",
    (
        "accounts.operations",
        "notifications.recipients",
    ): "member removal and administrator change call notifications explicitly",
    ("metering.jobs", "plants.stop_checks"): "breaks an import cycle",
    ("metering.operations", "metering.scheduler"): "breaks an import cycle",
    (
        "method_forecasts.weather_feeds",
        "method_forecasts.weather_extension_discovery",
    ): "breaks the cycle through background_admission, which imports weather_feeds",
    ("openmeteo.access", "openmeteo.client"): "breaks the cycle with client, which imports Access",
    ("outreach.offer_mail", "outreach.offer_pdf"): "keeps the PDF library out of the workers",
    (
        "platform_admin.outreach_forms",
        "outreach.offer_pdf",
    ): "keeps the PDF library out of start-up",
    (
        "platform_admin.outreach_offer_forms",
        "outreach.offer_pdf",
    ): "keeps the PDF library out of start-up",
    ("plants.operations", "metering.models"): "plant configuration schedules metering",
    ("plants.operations", "metering.scheduler"): "plant configuration schedules metering",
    ("trash", "change_requests.models"): "a purge removes change requests",
}


def _layer(module: str) -> str:
    parts = module.split(".")
    if module in PROJECT_MODULES:
        return "project"
    if parts[0] == "platform_admin":
        return "platform_admin"
    if module == "orchestration.models":
        return "dispatcher_state"
    if ".management.commands." in module:
        return "orchestration"
    if parts[0] == "api" or parts[-1] in HTTP_MODULES or parts[-1].endswith(("_api", "_views")):
        return "http"
    return parts[0]


def _rank(module: str) -> int:
    return next(index for index, names in enumerate(LAYERS) if _layer(module) in names)


def _parse_module(path: Path, package: str) -> ast.Module:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level:
            node.module = resolve_name("." * node.level + (node.module or ""), package)
            node.level = 0
    return tree


def _modules() -> Iterator[tuple[str, ast.Module]]:
    for path in sorted(PACKAGE.rglob("*.py")):
        relative = path.relative_to(PACKAGE).with_suffix("")
        if "migrations" in relative.parts or relative.name == "apps":
            continue
        parts = relative.parts[:-1] if relative.name == "__init__" else relative.parts
        if parts:
            package = ".".join(("pyracast", *relative.parent.parts))
            yield ".".join(parts), _parse_module(path, package)


def _names(node: ast.Import | ast.ImportFrom) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    assert node.level == 0
    # Each name may be a submodule; _internal trims it to the longest module that exists.
    return [f"{node.module}.{alias.name}" for alias in node.names]


def _imports(tree: ast.Module) -> Iterator[tuple[str, bool]]:
    def walk(node: ast.AST, deferred: bool) -> Iterator[tuple[str, bool]]:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.If) and ast.unparse(child.test) == "TYPE_CHECKING":
                continue
            if isinstance(child, ast.Import | ast.ImportFrom):
                yield from ((name, deferred or bool(child.is_lazy)) for name in _names(child))
            yield from walk(
                child, deferred or isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef)
            )

    return walk(tree, False)


def _internal(tree: ast.Module, modules: set[str]) -> Iterator[tuple[str, bool]]:
    for name, deferred in _imports(tree):
        if name.startswith("pyracast."):
            parts = name.removeprefix("pyracast.").split(".")
            while len(parts) > 1 and ".".join(parts) not in modules:
                parts.pop()
            yield ".".join(parts), deferred


def back_edges() -> set[tuple[str, str]]:
    modules = dict(_modules())
    return {
        (module, imported)
        for module, tree in modules.items()
        for imported, _deferred in _internal(tree, set(modules))
        if _rank(module) < _rank(imported)
    }


def deferred_imports() -> set[tuple[str, str]]:
    modules = dict(_modules())
    return {
        (module, imported)
        for module, tree in modules.items()
        for imported, deferred in _internal(tree, set(modules))
        if deferred
    }


def framework_imports_in_pure_modules() -> set[tuple[str, str]]:
    return {
        (module, name)
        for module, tree in _modules()
        if _layer(module) in PURE
        for name, _deferred in _imports(tree)
        if name.split(".")[0] in FRAMEWORKS
    }


def test_a_module_imported_from_its_package_keeps_its_own_layer() -> None:
    tree = ast.parse("from pyracast.plants import views\nfrom pyracast import errors\n")
    imported = {name for name, _deferred in _internal(tree, {"plants", "plants.views"})}
    assert imported == {"plants.views", "errors"}


def test_relative_imports_report_upward_edges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(f"{__name__}.PACKAGE", tmp_path)
    plants = tmp_path / "plants"
    plants.mkdir()
    (plants / "__init__.py").write_text("from . import views\n", encoding="utf-8")
    (plants / "views.py").touch()
    (plants / "report.py").write_text("from .. import method_forecasts\n", encoding="utf-8")
    (tmp_path / "method_forecasts.py").touch()
    assert back_edges() == {
        ("plants", "plants.views"),
        ("plants.report", "method_forecasts"),
    }


def test_lazy_imports_are_reported_as_deferred(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(f"{__name__}.PACKAGE", tmp_path)
    (tmp_path / "accounts.py").touch()
    (tmp_path / "regions.py").touch()
    (tmp_path / "plants.py").write_text(
        "lazy import pyracast.accounts\nlazy from pyracast import regions\n", encoding="utf-8"
    )
    assert deferred_imports() == {("plants", "accounts"), ("plants", "regions")}


def test_every_module_belongs_to_a_layer() -> None:
    known = {name for names in LAYERS for name in names}
    assert {_layer(module) for module, _tree in _modules()} <= known


def test_imports_follow_the_layer_order_except_listed_back_edges() -> None:
    assert back_edges() == set(BACK_EDGES)


def test_only_listed_imports_are_deferred() -> None:
    assert deferred_imports() == set(DEFERRED_IMPORTS)


def test_pure_modules_import_no_framework() -> None:
    assert framework_imports_in_pure_modules() == set()


def test_method_assembly_and_gate_use_only_pure_dependencies() -> None:
    modules = dict(_modules())
    assert {target.split(".")[0] for target, _ in _imports(modules["update_clock"])} <= (
        stdlib_module_names
    )
    for name in ("method_forecasts.assemble", "method_forecasts.gate"):
        assert name in modules
        assert {target.split(".")[0] for target, _ in _imports(modules[name])} <= {
            *stdlib_module_names,
            "numpy",
            "pyracast",
        }
        assert all(
            target.startswith("forecast_method.")
            or (name == "method_forecasts.assemble" and target == "method_forecasts.gate")
            or (name == "method_forecasts.gate" and target == "update_clock")
            for target, _ in _internal(modules[name], set(modules))
        )


def test_hosted_inputs_do_not_enter_customer_paths() -> None:
    modules = dict(_modules())
    scripts = PACKAGE.parents[1] / "scripts"
    trees = [
        *modules.items(),
        *((path.stem, _parse_module(path, scripts.name)) for path in scripts.glob("*.py")),
    ]
    for source, tree in trees:
        for target, _ in _internal(tree, set(modules)):
            if target.split(".")[0] == "hosted_weather":
                assert source.split(".")[0] in {
                    "hosted_weather",
                    "weather_centres",
                    "method_forecasts",
                }
            if target.split(".")[0] == "openmeteo":
                assert source.split(".")[0] in {
                    "openmeteo",
                    "hosted_weather",
                    "weather_centres",
                    "method_forecasts",
                }


def _importers(modules: dict[str, ast.Module]) -> dict[str, set[str]]:
    importers: dict[str, set[str]] = {name: set() for name in modules}
    for source, tree in modules.items():
        for target, _ in _internal(tree, set(modules)):
            importers.setdefault(target, set()).add(source)
    return importers


def test_only_the_centre_calculation_issuance_and_replay_load_the_base() -> None:
    assert _importers(dict(_modules()))["shared_correction.version"] == {
        "shared_correction.centre_version",
        "method_forecasts.issue",
        "method_forecasts.replay_versions",
    }


def test_region_approval_always_supplies_the_platform_hook() -> None:
    calls = []
    for path in PACKAGE.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = {"approve_region"} | {
            alias.asname
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            for alias in node.names
            if alias.name == "approve_region" and alias.asname
        }
        for call in ast.walk(tree):
            if not isinstance(call, ast.Call):
                continue
            target = call.func
            if (isinstance(target, ast.Name) and target.id in names) or (
                isinstance(target, ast.Attribute) and target.attr == "approve_region"
            ):
                calls.append((path, call.lineno))
                assert any(kw.arg == "on_approved" for kw in call.keywords), calls[-1]
    assert calls


def platform_constructions() -> set[str]:
    return {
        module
        for module, tree in _modules()
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == "Platform")
            or (isinstance(node.func, ast.Attribute) and node.func.attr == "Platform")
        )
    }


def test_only_the_console_and_operator_commands_act_as_the_platform() -> None:
    constructions = platform_constructions()
    assert constructions
    assert {
        module
        for module in constructions
        if _layer(module) != "platform_admin" and ".management.commands." not in module
    } == set()


ALLOWED_SECRETS_CALLS: frozenset[tuple[str, str, str]] = frozenset(
    {
        ("provider_retry.py", "draw_jitter_seconds", "randbelow"),
        ("accounts/adapters.py", "AccountAdapter.generate_unique_username", "token_hex"),
        ("accounts/feed_tokens.py", "issue_feed_secret", "token_urlsafe"),
        ("accounts/invitations.py", "compose_invitation", "token_urlsafe"),
        ("accounts/provider_signup.py", "issue_registration_id", "token_urlsafe"),
        ("accounts/session_tag.py", "issue_tag", "token_urlsafe"),
        ("links/connections.py", "_start", "token_hex"),
        ("links/connections.py", "_secret", "choice"),
        ("outreach/proof_access.py", "issue_proof_token", "token_urlsafe"),
        ("outreach/refusals.py", "issue_token", "token_urlsafe"),
    }
)
ALLOWED_SECRETS_FILES: frozenset[str] = frozenset(path for path, _, _ in ALLOWED_SECRETS_CALLS)
PURE_RETRY_RULES: frozenset[tuple[str, str]] = frozenset(
    {
        ("provider_retry.py", "retry_delay"),
        ("background/retry_policy.py", "BackoffPolicy.delay"),
        ("method_forecasts/weather_history_attempts.py", "FailedAttempt.retry_at"),
    }
)


class _EntropyVisitor(ast.NodeVisitor):
    def __init__(self, path: str, *, secrets_imported: bool, os_aliases: frozenset[str]) -> None:
        self.path = path
        self.secrets_imported = secrets_imported
        self.os_aliases = os_aliases
        self.scope: list[str] = []
        self.secrets_calls: list[tuple[str, str, str]] = []
        self.violations: list[str] = []

    @property
    def qualified_scope(self) -> str:
        return ".".join(self.scope)

    def _visit_scoped(self, name: str, node: ast.AST) -> None:
        self.scope.append(name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._visit_scoped(node.name, node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_scoped(node.name, node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_scoped(node.name, node)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self._visit_scoped("<lambda>", node)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            root = alias.name.split(".")[0]
            if root == "random":
                self.violations.append(f"{self.path}:{node.lineno}: forbidden random import")
            elif root == "secrets" and (
                alias.name != "secrets"
                or alias.asname is not None
                or self.path not in ALLOWED_SECRETS_FILES
            ):
                self.violations.append(f"{self.path}:{node.lineno}: forbidden secrets import")

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = node.module or ""
        if node.level == 0:
            root = module.split(".")[0]
            if root == "random":
                self.violations.append(f"{self.path}:{node.lineno}: forbidden random import")
            elif root == "secrets":
                self.violations.append(f"{self.path}:{node.lineno}: forbidden from-secrets import")
            elif module == "os" and any(alias.name in {"urandom", "*"} for alias in node.names):
                self.violations.append(f"{self.path}:{node.lineno}: forbidden os.urandom import")
        is_provider_retry = (node.level == 0 and module == "pyracast.provider_retry") or (
            node.level > 0 and (module == "provider_retry" or module.endswith(".provider_retry"))
        )
        if is_provider_retry and any(
            alias.name in {"draw_jitter_seconds", "*"} for alias in node.names
        ):
            self.violations.append(
                f"{self.path}:{node.lineno}: forbidden by-value import of draw_jitter_seconds"
            )

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == "secrets"
        ):
            entry = (self.path, self.qualified_scope, func.attr)
            self.secrets_calls.append(entry)
            if entry == ("provider_retry.py", "draw_jitter_seconds", "randbelow") and (
                len(node.args) != 1
                or node.keywords
                or ast.unparse(node.args[0]) != "MAX_JITTER_SECONDS + 1"
            ):
                self.violations.append(
                    f"{self.path}:{node.lineno}: draw_jitter_seconds must call "
                    "secrets.randbelow(MAX_JITTER_SECONDS + 1)"
                )
            for arg in node.args:
                self.visit(arg)
            for keyword in node.keywords:
                self.visit(keyword)
            return
        if (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id in self.os_aliases
            and func.attr == "urandom"
        ):
            self.violations.append(f"{self.path}:{node.lineno}: forbidden os.urandom call")
            for arg in node.args:
                self.visit(arg)
            for keyword in node.keywords:
                self.visit(keyword)
            return
        if (isinstance(func, ast.Name) and func.id == "draw_jitter_seconds") or (
            isinstance(func, ast.Attribute) and func.attr == "draw_jitter_seconds"
        ):
            if (self.path, self.qualified_scope) in PURE_RETRY_RULES:
                self.violations.append(
                    f"{self.path}:{node.lineno}: pure retry rule calls draw_jitter_seconds"
                )
            if isinstance(func, ast.Name) and self.path != "provider_retry.py":
                self.violations.append(
                    f"{self.path}:{node.lineno}: unqualified draw_jitter_seconds call"
                )
            if isinstance(func, ast.Attribute):
                self.visit(func.value)
            for arg in node.args:
                self.visit(arg)
            for keyword in node.keywords:
                self.visit(keyword)
            return
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if isinstance(node.value, ast.Name) and node.value.id == "secrets":
            self.violations.append(
                f"{self.path}:{node.lineno}: forbidden secrets reference ({ast.unparse(node)})"
            )
            return
        if (
            isinstance(node.value, ast.Name)
            and node.value.id in self.os_aliases
            and node.attr == "urandom"
        ):
            self.violations.append(f"{self.path}:{node.lineno}: forbidden os.urandom reference")
            return
        if node.attr == "draw_jitter_seconds" and self.path != "provider_retry.py":
            self.violations.append(
                f"{self.path}:{node.lineno}: forbidden draw_jitter_seconds reference"
            )
            self.visit(node.value)
            return
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load):
            if node.id == "secrets" and self.secrets_imported:
                self.violations.append(f"{self.path}:{node.lineno}: forbidden secrets reference")
            elif node.id == "draw_jitter_seconds" and self.path != "provider_retry.py":
                self.violations.append(
                    f"{self.path}:{node.lineno}: forbidden draw_jitter_seconds reference"
                )


def _scan_entropy_source(path: str, source: str) -> tuple[list[tuple[str, str, str]], list[str]]:
    tree = ast.parse(source)
    secrets_imported = False
    os_aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] == "secrets":
                    secrets_imported = True
                if alias.name == "os":
                    os_aliases.add(alias.asname or "os")
    visitor = _EntropyVisitor(
        path, secrets_imported=secrets_imported, os_aliases=frozenset(os_aliases)
    )
    visitor.visit(tree)
    return visitor.secrets_calls, visitor.violations


def test_random_sources_stay_out_of_decisions_and_only_at_the_allowed_boundaries() -> None:
    calls: list[tuple[str, str, str]] = []
    violations: list[str] = []
    for file_path in sorted(PACKAGE.rglob("*.py")):
        relative = file_path.relative_to(PACKAGE).as_posix()
        file_calls, file_violations = _scan_entropy_source(
            relative, file_path.read_text(encoding="utf-8")
        )
        calls.extend(file_calls)
        violations.extend(file_violations)
    assert violations == []
    assert sorted(calls) == sorted(ALLOWED_SECRETS_CALLS)


def test_the_entropy_guard_catches_hidden_sources_and_boundary_bypasses() -> None:
    for path, source in (
        ("example.py", "import random\n"),
        ("example.py", "import random as rng\n"),
        ("example.py", "from random import randint\n"),
        ("example.py", "from os import urandom\n"),
        ("example.py", "import os\nos.urandom(4)\n"),
        ("example.py", "import os as operating_system\noperating_system.urandom(4)\n"),
        ("provider_retry.py", "from secrets import randbelow\n"),
        ("provider_retry.py", "import secrets as s\n"),
        ("example.py", "import secrets\n"),
        ("provider_retry.py", "import secrets\ndef other():\n    return getattr(secrets, 'x')\n"),
        ("provider_retry.py", "import secrets\ndef other():\n    return secrets.randbelow\n"),
        (
            "provider_retry.py",
            "import secrets\ndef draw_jitter_seconds():\n"
            "    return secrets.randbelow(MAX_JITTER_SECONDS)\n",
        ),
        (
            "provider_retry.py",
            "import secrets\ndef draw_jitter_seconds():\n"
            "    return secrets.randbelow(MAX_JITTER_SECONDS + 1, bad=1)\n",
        ),
        ("example.py", "from pyracast.provider_retry import draw_jitter_seconds\n"),
        ("example.py", "from .provider_retry import draw_jitter_seconds as draw\n"),
        ("sub/example.py", "from ..provider_retry import draw_jitter_seconds\n"),
        (
            "example.py",
            "from pyracast import provider_retry\nDRAW = provider_retry.draw_jitter_seconds\n",
        ),
        (
            "provider_retry.py",
            "def retry_delay():\n    return draw_jitter_seconds()\n",
        ),
        (
            "background/retry_policy.py",
            "from pyracast import provider_retry\n"
            "class BackoffPolicy:\n"
            "    def delay(self):\n"
            "        return provider_retry.draw_jitter_seconds()\n",
        ),
        (
            "method_forecasts/weather_history_attempts.py",
            "from pyracast import provider_retry\n"
            "class FailedAttempt:\n"
            "    def retry_at(self):\n"
            "        return provider_retry.draw_jitter_seconds()\n",
        ),
    ):
        _calls, violations = _scan_entropy_source(path, source)
        assert violations, (path, source)

    calls, violations = _scan_entropy_source(
        "provider_retry.py",
        "import secrets\ndef other():\n    return secrets.randbelow(31)\n",
    )
    assert violations == []
    assert calls == [("provider_retry.py", "other", "randbelow")]
    assert set(calls) - ALLOWED_SECRETS_CALLS

    lambda_calls, lambda_violations = _scan_entropy_source(
        "provider_retry.py",
        "import secrets\ndef draw_jitter_seconds():\n"
        "    return (lambda: secrets.randbelow(31))()\n",
    )
    assert lambda_violations == []
    assert lambda_calls == [("provider_retry.py", "draw_jitter_seconds.<lambda>", "randbelow")]
    assert set(lambda_calls) - ALLOWED_SECRETS_CALLS

    benign_calls, benign_violations = _scan_entropy_source(
        "accounts/example.py",
        "# import random and secrets.randbelow(31) in comments are ignored\n"
        "from pyracast.accounts.stored_secrets import decrypts\n"
        "def helper(secrets: tuple[str, ...]) -> bool:\n"
        "    return 'x' in secrets\n",
    )
    assert benign_calls == []
    assert benign_violations == []


def test_starting_a_process_loads_no_pdf_workbook_or_web_layer(tmp_path: Path) -> None:
    stop = tmp_path / "stop"
    stop.touch()
    probe = f"""
import json, sys
from django.core.management import execute_from_command_line, load_command_class
for command in ("dispatch", "worker"):
    execute_from_command_line(["pyracast", command, "--stop-file", {str(stop)!r}])
from dramatiq.brokers.stub import StubBroker
from pyracast.orchestration.kinds import register_actors
register_actors(StubBroker())
watched = (
    load_command_class("pyracast.platform_admin", "check_delivery_health"),
    load_command_class("pyracast.notifications", "transmitting_mail"),
)
def loaded(*names):
    return [name for name in names if name in sys.modules]
background = loaded("fpdf", "fontTools", "openpyxl", "pyracast.urls")
import pyracast.urls
print(json.dumps({{
    "background": background,
    "web": loaded("fpdf", "fontTools", "openpyxl"),
    "watchdog_checks": [list(command.requires_system_checks) for command in watched],
}}))
"""
    completed = subprocess.run(  # noqa: S603 -- runs this interpreter with an inline probe.
        [sys.executable, "-c", probe],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "DJANGO_SETTINGS_MODULE": "tests.settings"},
        timeout=60,
    )
    assert json.loads(completed.stdout) == {
        "background": [],
        "web": [],
        "watchdog_checks": [[], []],
    }


def test_makers_depend_only_on_transport_and_the_reading_contract() -> None:
    for module, tree in _modules():
        if module.startswith("links.makers"):
            for node in ast.walk(tree):
                if isinstance(node, ast.Import | ast.ImportFrom):
                    for name in _names(node):
                        assert name.split(".")[0] in stdlib_module_names | {
                            "httpx"
                        } or name.startswith(
                            (
                                "pyracast.links.contract.",
                                "pyracast.links.makers.",
                                "pyracast.outbound.",
                            )
                        ), (module, name)
