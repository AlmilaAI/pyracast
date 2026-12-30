import ast
import re
from collections.abc import Callable
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "pyracast"
RETIRED_SELECTORS = {
    "MethodDay",
    "method_day",
    "method_days",
    "day_issue",
    "retrospective_days",
    "plans_with_issue_ids",
    "official_plan_issue_ids",
}


def _retired_forecast_references(relative: Path, source: str) -> set[str]:
    if "migrations" in relative.parts:
        return set()
    calls = {"retrospective_days", "plans_with_issue_ids", "official_plan_issue_ids"}
    tree = ast.parse(source, filename=str(relative))
    forbidden = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            forbidden.update({node.name} & RETIRED_SELECTORS)
        elif isinstance(node, ast.alias):
            forbidden.update({node.name.rsplit(".", 1)[-1]} & RETIRED_SELECTORS)
        elif isinstance(node, ast.Name):
            forbidden.update({node.id} & calls)
        elif isinstance(node, ast.Attribute):
            forbidden.update({node.attr} & calls)
    return forbidden


def test_customer_reads_do_not_reference_retired_forecast_readers() -> None:
    violations = {}
    for source in PACKAGE.rglob("*.py"):
        relative = source.relative_to(PACKAGE)
        if forbidden := _retired_forecast_references(relative, source.read_text(encoding="utf-8")):
            violations[relative.as_posix()] = forbidden
    assert violations == {}


def _unexpected_forecast_reads(relative: Path, source: str) -> set[str]:
    from pyracast.plants.models import MethodIssue, PlantMethodFacts

    replay = "method_forecasts/plan_replay.py"
    if relative.as_posix() in {"plants/models.py", "trash.py"} or "migrations" in relative.parts:
        return set()
    if relative.parts[0] == "method_forecasts" and relative.as_posix() != replay:
        return set()
    models = {MethodIssue.__name__, PlantMethodFacts.__name__}
    tables = {"plants_methodissue", "plants_plantmethodfacts"}
    reverse_relations = {f"{name.lower()}_set" for name in models}
    model_symbols = models | {"MethodIssueOrigin"}
    selectors = {
        "chosen_days",
        "chosen_retrospective_day",
        "comparison_issues_by_id",
        "current_clock_pin",
        "current_forward_days",
        "issue_options",
        "issues_by_id",
        "issued_date_bounds",
        "issued_days",
        "issue_is_stale",
        "latest_current_issue_at",
        "plan_replay_issues",
        "retrospective_options",
    }
    selector_modules = {"issued_forecasts", "issue_choice"}
    tree = ast.parse(source, filename=str(relative))
    allowed = {
        "plants/history.py": {
            "issue_choice",
            "chosen_days",
            "MethodIssueOrigin",
            "issued_forecasts",
        },
        "plants/issue_choice.py": {
            "MethodIssue",
            "current_forward_days",
            "comparison_issues_by_id",
            "issued_forecasts",
            "issue_options",
            "issues_by_id",
        },
        "plants/incident_forecasts.py": {"MethodIssue"},
        "plants/standing_forecast.py": {"MethodIssue"},
        "plants/method_outlook.py": {
            "issued_forecasts",
            "issue_is_stale",
            "MethodIssue",
            "MethodIssueOrigin",
        },
        "plants/comparison_figure.py": {"MethodIssue", "MethodIssueOrigin"},
        "plants/present_version.py": {"MethodIssue", "MethodIssueOrigin"},
        replay: {"MethodIssue", "issued_forecasts", "plan_replay_issues"},
        "plants/performance.py": {
            "MethodIssue",
            "MethodIssueOrigin",
            "issue_choice",
            "issued_forecasts",
            "comparison_issues_by_id",
            "issue_options",
            "retrospective_options",
        },
        "plants/plant_days.py": {"MethodIssueOrigin", "issue_choice", "chosen_days"},
        "plants/plant_export.py": {
            "issue_choice",
            "issued_forecasts",
            "issue_options",
            "comparison_issues_by_id",
            "current_forward_days",
            "issued_date_bounds",
        },
        "plants/issued_forecasts.py": {
            "MethodIssue",
            "MethodIssue.objects",
            "MethodIssueOrigin",
        }
        | selectors,
        "change_requests/zero_price_hours.py": {"issue_choice", "current_forward_days"},
        "notifications/models.py": {"MethodIssue"},
        "notifications/preparation.py": {"MethodIssue", "issue_choice"},
        "notifications/forecast_updates.py": {"issue_choice", "issued_forecasts"},
        "notifications/reminder_slot.py": {
            "current_forward_days",
            "issue_choice",
            "issued_date_bounds",
            "issued_days",
            "issued_forecasts",
        },
        "notifications/report_data.py": {"issue_choice", "issued_forecasts"},
        "orchestration/portfolio.py": {
            "MethodIssue",
            "MethodIssue.objects",
            "MethodIssueOrigin",
            "chosen_days",
            "issue_choice",
            "issue_is_stale",
            "issued_forecasts",
        },
        "outreach/evidence.py": {"MethodIssue", "MethodIssueOrigin", "issued_forecasts"},
        "platform_admin/plant_list.py": {
            "issued_forecasts",
            "latest_current_issue_at",
            "current_clock_pin",
        },
        "platform_admin/records.py": {"MethodIssue", "plants_methodissue"},
        "platform_admin/trial_adoption.py": {"issued_forecasts"},
        "schema_objects.py": tables,
    }.get(relative.as_posix(), set())
    reads = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.alias):
            imported = node.name.rsplit(".", 1)[-1]
            reads.update({imported} & (model_symbols | selectors | selector_modules))
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            reads.update({node.module.rsplit(".", 1)[-1]} & selector_modules)
        elif isinstance(node, ast.Name):
            reads.update({node.id} & model_symbols)
        elif isinstance(node, ast.Attribute):
            reads.update({node.attr} & (model_symbols | reverse_relations))
            if (
                node.attr == "objects"
                and isinstance(node.value, ast.Name)
                and node.value.id in models
            ):
                reads.add(f"{node.value.id}.objects")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                reads.update({node.func.id} & selectors)
            elif isinstance(node.func, ast.Attribute):
                reads.update({node.func.attr} & selectors)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            reads.update(table for table in tables if table in node.value.lower())
    return reads - allowed


def test_customer_reads_and_forecast_email_use_only_the_shared_forecast_selector() -> None:
    violations = {}
    for source in PACKAGE.rglob("*.py"):
        relative = source.relative_to(PACKAGE)
        if unexpected := _unexpected_forecast_reads(relative, source.read_text(encoding="utf-8")):
            violations[relative.as_posix()] = unexpected
    assert violations == {}


@pytest.mark.parametrize(
    ("module", "expected"),
    [
        ("plants/plan_comparison.py", {"MethodIssue", "MethodIssue.objects"}),
        ("method_forecasts/plan_replay.py", {"MethodIssue.objects"}),
    ],
)
def test_plan_comparison_modules_cannot_query_method_issues_directly(
    module: str, expected: set[str]
) -> None:
    direct_read = "from pyracast.plants.models import MethodIssue\nMethodIssue.objects.all()"
    assert _unexpected_forecast_reads(Path(module), direct_read) == expected


def _unguarded_method_issue_queries(source: str) -> list[int]:
    tree = ast.parse(source)
    parents: dict[ast.AST, ast.AST] = {}
    for owner in ast.walk(tree):
        for child in ast.iter_child_nodes(owner):
            parents[child] = owner
    unguarded: list[int] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and node.attr == "objects"
            and isinstance(node.value, ast.Name)
            and node.value.id == "MethodIssue"
        ):
            parent = parents.get(node)
            grandparent = parents.get(parent) if parent is not None else None
            if not (
                isinstance(parent, ast.Attribute)
                and parent.attr == "customer_visible"
                and isinstance(grandparent, ast.Call)
                and grandparent.func is parent
            ):
                unguarded.append(node.lineno)
    return sorted(unguarded)


def test_issued_forecasts_guards_every_method_issue_query_with_customer_visible() -> None:
    source = (PACKAGE / "plants" / "issued_forecasts.py").read_text(encoding="utf-8")
    assert _unguarded_method_issue_queries(source) == []


def test_customer_visible_guard_detector_catches_unguarded_method_issue_queries() -> None:
    assert _unguarded_method_issue_queries("MethodIssue.objects.filter(pk=1)") == [1]
    assert (
        _unguarded_method_issue_queries("MethodIssue.objects.customer_visible().filter(pk=1)") == []
    )


def test_the_console_reads_a_forecast_summary_through_the_shared_selector() -> None:
    source = (
        "from pyracast.plants.issued_forecasts import latest_current_issue_at\n"
        "from pyracast.plants.models import MethodIssue\n"
        "latest_current_issue_at(region)\n"
        "MethodIssue.objects.all()"
    )
    assert _unexpected_forecast_reads(Path("platform_admin/plant_list.py"), source) == {
        "MethodIssue",
        "MethodIssue.objects",
    }


@pytest.mark.parametrize(
    ("detector", "path", "source", "expected"),
    [
        (
            _unexpected_forecast_reads,
            "plants/plant_export.py",
            "from pyracast.plants.issued_forecasts import current_clock_pin",
            "current_clock_pin",
        ),
        (
            _retired_forecast_references,
            "method_forecasts/status.py",
            "retrospective_days()",
            "retrospective_days",
        ),
        (
            _retired_forecast_references,
            "plants/plant_days.py",
            "from pyracast.plants.issued_forecasts import retrospective_days",
            "retrospective_days",
        ),
        (
            _retired_forecast_references,
            "plants/history.py",
            "from pyracast.plants.forecasting import retrospective_days",
            "retrospective_days",
        ),
    ],
)
def test_forecast_read_scans_detect_forbidden_references(
    detector: Callable[[Path, str], set[str]], path: str, source: str, expected: str
) -> None:
    assert expected in detector(Path(path), source)


def test_the_day_forecast_read_uses_the_shared_estimate_selector() -> None:
    selector = re.compile(r"\bchosen_days\(")
    readers = {
        source.relative_to(PACKAGE).as_posix()
        for source in PACKAGE.rglob("*.py")
        if selector.search(source.read_text(encoding="utf-8"))
    }
    assert readers == {
        "orchestration/portfolio.py",
        "plants/issue_choice.py",
        "plants/history.py",
        "plants/plant_days.py",
    }


FORECAST_EMAIL_COMPOSITION = {
    "preparation.py",
    "forecast_updates.py",
    "report_data.py",
    "presentation.py",
    "rendering.py",
    "workbook.py",
    "mail.py",
    "reminder_slot.py",
    "overview.py",
    "reminder_notice.py",
    "management/commands/preview_forecast_email.py",
}


def _forecast_email_import_violations(relative: Path, tree: ast.Module) -> set[str]:
    issued_module = "plants.issued_forecasts"
    allowed_selectors = {f"{issued_module}.Issued", f"{issued_module}.issued_days"}
    package = ("pyracast", "notifications", *relative.parts[:-1])
    violations = set()
    for node in ast.walk(tree):
        direct_selector_import = False
        if isinstance(node, ast.Import):
            imports = {alias.name.removeprefix("pyracast.") for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            base = package[: len(package) - node.level + 1] if node.level else ()
            if node.module is not None:
                base = (*base, node.module)
            module = ".".join(base)
            imports = {
                name.removeprefix("pyracast.")
                for name in (module, *(f"{module}.{alias.name}" for alias in node.names))
            }
            direct_selector_import = module == f"pyracast.{issued_module}"
        else:
            continue

        issued_imports = {
            name
            for name in imports
            if name == issued_module or name.startswith(f"{issued_module}.")
        }
        if direct_selector_import:
            issued_imports -= {issued_module, *allowed_selectors}
        violations.update(issued_imports)
    return violations


def test_forecast_email_composition_reads_only_issued_days() -> None:
    notifications = Path(__file__).resolve().parents[1] / "src" / "pyracast" / "notifications"
    missing = {name for name in FORECAST_EMAIL_COMPOSITION if not (notifications / name).is_file()}
    assert not missing
    for source in notifications.rglob("*.py"):
        relative = source.relative_to(notifications)
        violations = _forecast_email_import_violations(
            relative, ast.parse(source.read_bytes(), filename=str(relative))
        )
        assert not violations, (relative, violations)


def test_forecast_email_composition_detects_forbidden_imports_and_model_references() -> None:
    for source in (
        "from pyracast.plants import issued_forecasts",
        "import pyracast.plants.issued_forecasts",
        "from pyracast.plants.issued_forecasts import method_days",
    ):
        assert _forecast_email_import_violations(Path("preparation.py"), ast.parse(source)), source

    allowed = ast.parse("from ..plants.issued_forecasts import Issued, issued_days")
    assert not _forecast_email_import_violations(Path("preparation.py"), allowed)


def _customer_forecast_choice_violations(relative: Path, tree: ast.AST) -> set[str]:
    choice_module = "plants.issue_choice"
    forbidden = {choice_module, "plants.forecast_selection"}
    allowed_choice = {f"{choice_module}.Chosen", f"{choice_module}.current_forward_days"}
    package = ("pyracast", "notifications", *relative.parts[:-1])
    violations: set[str] = set()
    for node in ast.walk(tree):
        direct_choice_import = False
        if isinstance(node, ast.Import):
            imports = {alias.name.removeprefix("pyracast.") for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            base = package[: len(package) - node.level + 1] if node.level else ()
            if node.module is not None:
                base = (*base, node.module)
            module = ".".join(base)
            imports = {
                name.removeprefix("pyracast.")
                for name in (module, *(f"{module}.{alias.name}" for alias in node.names))
                if name
            }
            direct_choice_import = module == f"pyracast.{choice_module}"
        else:
            continue
        matched = {
            name
            for name in imports
            if any(name == mod or name.startswith(f"{mod}.") for mod in forbidden)
        }
        if direct_choice_import:
            matched -= {choice_module, *allowed_choice}
        violations.update(matched)
    return violations


def test_notifications_do_not_use_the_customer_forecast_choice() -> None:
    notifications = Path(__file__).resolve().parents[1] / "src" / "pyracast" / "notifications"
    for source in notifications.rglob("*.py"):
        relative = source.relative_to(notifications)
        violations = _customer_forecast_choice_violations(
            relative, ast.parse(source.read_bytes(), filename=str(relative))
        )
        assert not violations, (relative, violations)


def test_notifications_choice_guard_rejects_package_selection_and_other_choice_imports() -> None:
    for path, source in (
        (Path("jobs.py"), "from pyracast.plants import forecast_selection"),
        (Path("issue_mail_status.py"), "from pyracast.plants import forecast_selection"),
        (Path("jobs.py"), "from ..plants import forecast_selection"),
        (Path("jobs.py"), "from pyracast.plants.forecast_selection import select_forecast"),
        (Path("jobs.py"), "import pyracast.plants.forecast_selection"),
        (Path("jobs.py"), "from pyracast.plants import issue_choice"),
        (Path("jobs.py"), "from ..plants import issue_choice"),
        (Path("jobs.py"), "from pyracast.plants.issue_choice import chosen_days"),
        (Path("jobs.py"), "from ..plants.issue_choice import chosen_days"),
        (Path("jobs.py"), "import pyracast.plants.issue_choice"),
    ):
        assert _customer_forecast_choice_violations(path, ast.parse(source)), (path, source)

    for source in (
        "from pyracast.plants.issue_choice import Chosen, current_forward_days",
        "from ..plants.issue_choice import Chosen, current_forward_days",
    ):
        assert not _customer_forecast_choice_violations(Path("reminder_slot.py"), ast.parse(source))
