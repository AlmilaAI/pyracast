import ast
from collections.abc import Iterator
from pathlib import Path
from sys import stdlib_module_names

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "pyracast"

# Lower layers never import higher ones; the allowlists below only shrink.
LAYERS: tuple[tuple[str, ...], ...] = (
    (
        "collection_window",
        "eic",
        "event_details",
        "forecast_method",
        "intervals",
        "irradiance",
        "languages",
        "local_time",
        "log_lines",
        "provider_readings",
        "provider_retry",
        "shutdown",
        "solar",
        "update_clock",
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
    ),
    ("epias", "mail", "maintenance", "openmeteo", "outbound", "providers"),
    ("accounts",),
    ("regions",),
    ("connections",),
    ("calculation", "forecasts"),
    ("plants",),
    ("operator_commands",),
    ("hosted_weather", "incidents", "metering"),
    ("method_forecasts",),
    ("change_requests", "notifications"),
    ("trash", "purge_warning", "retention", "erasure"),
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
        "accounts.account_mail",
        "notifications.formats",
    ): "account mail shows moments and offsets with the forecast mail formats",
    (
        "accounts.operations",
        "notifications.recipients",
    ): "member removal and administrator change call notifications explicitly",
    ("accounts.session_lock", "api.errors"): "the busy-session answer reuses the API error body",
    ("accounts.session_tag", "api.errors"): "the changed-session answer reuses the API error body",
    (
        "accounts.social_views",
        "platform_admin.navigation",
    ): "a provider sign-in keeps a console return checked by the console's own validator",
    (
        "accounts.stored_secrets",
        "connections.contracts",
    ): "secret re-encryption walks provider credentials",
    (
        "accounts.stored_secrets",
        "connections.models",
    ): "secret re-encryption walks provider credentials",
    (
        "accounts.stored_secrets",
        "connections.secrets",
    ): "secret re-encryption walks provider credentials",
    ("forecasts.acquisition", "plants.forecast_sources"): "snapshot composition lives in plants",
    (
        "forecasts.historical_import",
        "plants.models",
    ): "an import checks the configurations of the plants it feeds",
    (
        "forecasts.historical_import",
        "plants.preparation",
    ): "an import prepares calibrations of its plants",
    (
        "forecasts.snapshot_restore",
        "plants.preparation",
    ): "a restore prepares calibrations of its plants",
    ("plants.incident_forecasts", "incidents.evidence"): "plant analytics read incidents",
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
    ("plants.production", "metering.models"): "the production read returns serialized rows",
    ("plants.production", "plants.serializers"): "the production read returns serialized rows",
    ("providers", "connections.contracts"): "adapters take the binding row",
    ("providers", "connections.models"): "adapters take the binding row",
    ("providers", "connections.secrets"): "adapters take the binding row",
    (
        "regions.operations",
        "connections.models",
    ): "binding configuration writes the provider binding of a region",
}

# Each entry is a function-level pyracast import that breaks a cycle, with its reason.
FUNCTION_IMPORTS: dict[tuple[str, str], str] = {
    (
        "accounts.operations",
        "notifications.recipients",
    ): "member removal and administrator change call notifications explicitly",
    ("forecasts.actuals", "forecasts.history"): "breaks an import cycle",
    (
        "forecasts.historical_import",
        "plants.preparation",
    ): "an import prepares calibrations of its plants",
    ("metering.jobs", "plants.preparation"): "breaks an import cycle",
    ("metering.operations", "metering.scheduler"): "breaks an import cycle",
    ("plants.forecasting", "plants.forecast_archive"): "breaks an import cycle",
    ("plants.operations", "metering.models"): "plant configuration schedules metering",
    ("plants.operations", "metering.scheduler"): "plant configuration schedules metering",
    ("plants.preparation", "plants.automation"): "plant analytics read metering",
    ("trash", "change_requests.models"): "a purge removes change requests",
}


def _layer(module: str) -> str:
    parts = module.split(".")
    if module in PROJECT_MODULES:
        return "project"
    if parts[0] == "platform_admin":
        return "platform_admin"
    if ".management.commands." in module:
        return "orchestration"
    if parts[0] == "api" or parts[-1] in HTTP_MODULES or parts[-1].endswith(("_api", "_views")):
        return "http"
    return parts[0]


def _rank(module: str) -> int:
    return next(index for index, names in enumerate(LAYERS) if _layer(module) in names)


def _modules() -> Iterator[tuple[str, ast.Module]]:
    for path in sorted(PACKAGE.rglob("*.py")):
        relative = path.relative_to(PACKAGE).with_suffix("")
        if "migrations" in relative.parts or relative.name == "apps":
            continue
        parts = relative.parts[:-1] if relative.name == "__init__" else relative.parts
        if parts:
            yield ".".join(parts), ast.parse(path.read_text(encoding="utf-8"))


def _names(node: ast.Import | ast.ImportFrom) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    # Each name may be a submodule; _internal trims it to the longest module that exists.
    return [f"{node.module}.{alias.name}" for alias in node.names]


def _imports(tree: ast.Module) -> Iterator[tuple[str, bool]]:
    def walk(node: ast.AST, nested: bool) -> Iterator[tuple[str, bool]]:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.If) and ast.unparse(child.test) == "TYPE_CHECKING":
                continue
            if isinstance(child, ast.Import | ast.ImportFrom):
                yield from ((name, nested) for name in _names(child))
            yield from walk(child, nested or isinstance(child, ast.FunctionDef))

    return walk(tree, False)


def _internal(tree: ast.Module, modules: set[str]) -> Iterator[tuple[str, bool]]:
    for name, nested in _imports(tree):
        if name.startswith("pyracast."):
            parts = name.removeprefix("pyracast.").split(".")
            while len(parts) > 1 and ".".join(parts) not in modules:
                parts.pop()
            yield ".".join(parts), nested


def back_edges() -> set[tuple[str, str]]:
    modules = dict(_modules())
    return {
        (module, imported)
        for module, tree in modules.items()
        for imported, _nested in _internal(tree, set(modules))
        if _rank(module) < _rank(imported)
    }


def function_imports() -> set[tuple[str, str]]:
    modules = dict(_modules())
    return {
        (module, imported)
        for module, tree in modules.items()
        for imported, nested in _internal(tree, set(modules))
        if nested
    }


def framework_imports_in_pure_modules() -> set[tuple[str, str]]:
    return {
        (module, name)
        for module, tree in _modules()
        if _layer(module) in PURE
        for name, _nested in _imports(tree)
        if name.split(".")[0] in FRAMEWORKS
    }


def test_a_module_imported_from_its_package_keeps_its_own_layer() -> None:
    tree = ast.parse("from pyracast.forecasts import views\nfrom pyracast import errors\n")
    imported = {name for name, _nested in _internal(tree, {"forecasts", "forecasts.views"})}
    assert imported == {"forecasts.views", "errors"}


def test_every_module_belongs_to_a_layer() -> None:
    known = {name for names in LAYERS for name in names}
    assert {_layer(module) for module, _tree in _modules()} <= known


def test_imports_follow_the_layer_order_except_listed_back_edges() -> None:
    assert back_edges() == set(BACK_EDGES)


def test_function_level_imports_are_only_the_listed_cycle_breakers() -> None:
    assert function_imports() == set(FUNCTION_IMPORTS)


def test_pure_modules_import_no_framework() -> None:
    assert framework_imports_in_pure_modules() == set()


def test_shadow_assembly_and_gate_use_only_pure_dependencies() -> None:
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
        *(
            (path.stem, ast.parse(path.read_text(encoding="utf-8")))
            for path in scripts.glob("*.py")
        ),
    ]
    for source, tree in trees:
        for target, _ in _internal(tree, set(modules)):
            if target.split(".")[0] == "hosted_weather":
                assert source.split(".")[0] in {"hosted_weather", "method_forecasts"}
            if target.split(".")[0] == "openmeteo":
                assert source.split(".")[0] in {
                    "openmeteo",
                    "hosted_weather",
                    "openmeteo_fetch",
                    "method_forecasts",
                }


def test_only_the_replay_loads_candidate_versions() -> None:
    modules = dict(_modules())
    assert "forecast_method.candidates" in modules
    importers = {
        source
        for source, tree in modules.items()
        for target, _ in _internal(tree, set(modules))
        if target == "forecast_method.candidates"
    }
    assert importers == {
        "method_forecasts.replay_reads",
        "method_forecasts.management.commands.replay_forecast_method",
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
