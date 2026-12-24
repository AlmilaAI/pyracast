import ast
import gc
import re
import shutil
import subprocess
import tomllib
from collections import Counter
from pathlib import Path

import pytest
import yaml
from django.conf import settings

from pyracast import settings as project_settings
from tests.support.locked_scripts import run_web_check_script
from tests.support.raw_status_ratchet import ALLOWLIST, find_raw_status_writes

TESTS = Path(__file__).resolve().parent
LOCMEM = "django.core.mail.backends.locmem.EmailBackend"


def _imported_modules(path: Path, root: Path) -> set[str]:
    package = ["tests", *path.relative_to(root).parent.parts]
    modules: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom):
            base = package[: len(package) - node.level + 1] if node.level else []
            module = ".".join([*base, *([node.module] if node.module else [])])
            modules.add(module)
            modules.update(f"{module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
    return modules


def _test_module_imports(root: Path) -> dict[str, list[str]]:
    importers = {
        path.relative_to(root).as_posix(): sorted(
            {
                match.group()
                for module in _imported_modules(path, root)
                if (match := re.match(r"tests\.test_\w+", module))
            }
        )
        for path in sorted(root.rglob("*.py"))
    }
    return {path: modules for path, modules in importers.items() if modules}


def test_no_test_module_imports_another_test_module() -> None:
    assert _test_module_imports(TESTS) == {}


def test_the_import_ratchet_resolves_relative_and_package_imports(tmp_path: Path) -> None:
    tests = tmp_path / "tests"
    (tests / "support").mkdir(parents=True)
    (tests / "test_beta.py").write_text(
        "from . import test_alpha\nfrom .test_alpha import helper\n", encoding="utf-8"
    )
    (tests / "test_gamma.py").write_text(
        "from tests import test_alpha, conftest\nimport tests.test_alpha\n", encoding="utf-8"
    )
    (tests / "support" / "builders.py").write_text(
        "from ..test_alpha import helper\nfrom . import domain\nfrom tests.support import x\n",
        encoding="utf-8",
    )
    (tests / "test_alpha.py").write_text("from tests.support.domain import NOW\n", encoding="utf-8")

    assert _test_module_imports(tests) == {
        "support/builders.py": ["tests.test_alpha"],
        "test_beta.py": ["tests.test_alpha"],
        "test_gamma.py": ["tests.test_alpha"],
    }


def test_mail_is_captured_in_memory_for_every_mailer() -> None:
    assert settings.MAILERS
    assert {mailer["BACKEND"] for mailer in settings.MAILERS.values()} == {LOCMEM}


def test_signups_answer_without_the_minimum_answer_time_in_the_suite() -> None:
    assert project_settings.PYRACAST_SIGNUP_MINIMUM_ANSWER_SECONDS == 1
    assert settings.PYRACAST_SIGNUP_MINIMUM_ANSWER_SECONDS == 0


def _modules_matching(pattern: str) -> set[str]:
    return {
        path.stem
        for path in TESTS.glob("test_*.py")
        if re.search(pattern, path.read_text(encoding="utf-8"))
    }


@pytest.mark.parametrize(
    ("marker", "pattern"),
    [
        ("migration", r"MigrationExecutor|interrupt_migrate"),
        (
            "subprocess",
            r"subprocess\.(run|Popen|check_output|check_call)\("
            r"|from tests\.support\.isolated_git import",
        ),
    ],
)
def test_selection_markers_cover_every_module_that_needs_them(marker: str, pattern: str) -> None:
    from tests.conftest import MODULE_MARKERS

    marked = {module for module, markers in MODULE_MARKERS.items() if marker in markers}

    assert marked == _modules_matching(pattern) - {"test_suite_conventions"}


def test_a_module_named_like_a_migration_test_is_a_migration_module(tmp_path: Path) -> None:
    from tests.conftest import migration_modules

    for name in (
        "test_plan_link_migration",
        "test_vocabulary_migrations",
        "test_migration_command",
        "test_migrations_cleanup",
        "helper_migration",
    ):
        (tmp_path / f"{name}.py").touch()

    assert migration_modules(tmp_path) == {"test_plan_link_migration", "test_vocabulary_migrations"}


TOOLING_PATTERN = (
    r"(?m)^\s*(?:from|import) (?:deploy|scripts)\b"
    r'|/ "(?:deploy|\.agents|\.github)\b'
    r'|"\.(?:github|agents)/'
    r"|tests\.support\.workflows"
)


def test_tooling_marks_every_module_that_exercises_repository_tooling() -> None:
    from tests.conftest import TOOLING

    assert _modules_matching(TOOLING_PATTERN) | {"test_suite_conventions"} == TOOLING


def test_browser_scenarios_are_marked_and_left_out_of_the_default_run() -> None:
    from tests.conftest import MODULE_MARKERS

    scenarios = {path.stem for path in (TESTS / "e2e").glob("test_*.py")}
    pytest_options = tomllib.loads((TESTS.parent / "pyproject.toml").read_text(encoding="utf-8"))
    addopts = pytest_options["tool"]["pytest"]["addopts"]

    assert scenarios
    assert {module for module, markers in MODULE_MARKERS.items() if "browser" in markers} == (
        scenarios
    )
    assert not scenarios & {path.stem for path in TESTS.glob("test_*.py")}
    assert addopts[addopts.index("-m") + 1] == "not browser"


def test_the_invariant_audit_names_existing_database_modules() -> None:
    from tests.conftest import INVARIANT_AUDIT

    assert _modules_matching(r"django_db") >= INVARIANT_AUDIT
    assert {"test_admin_health_queries", "test_admin_health_views"} <= INVARIANT_AUDIT


def test_selection_markers_are_applied_by_module(request: pytest.FixtureRequest) -> None:
    assert request.node.get_closest_marker("tooling") is not None
    assert request.node.get_closest_marker("migration") is None


def test_a_full_garbage_collection_waits_for_the_end_of_a_test() -> None:
    from tests import conftest

    gc.collect()
    gc.collect(1)
    assert list(conftest.pytest_runtest_teardown()) == [None]
    assert gc.get_count()[2] > 0, "A full collection ran before one was due."

    for _ in range(conftest.FULL_COLLECTION_BETWEEN_TESTS):
        gc.collect(1)
    due = gc.get_count()[2]
    assert conftest.FULL_COLLECTION_BETWEEN_TESTS <= due < gc.get_threshold()[2]

    assert list(conftest.pytest_runtest_teardown()) == [None]

    assert gc.get_count()[2] == 0


def test_the_coverage_floor_and_every_scanner_read_the_deployment_code() -> None:
    root = TESTS.parent
    coverage = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["tool"]
    sonar = dict(
        line.split("=", 1)
        for line in (root / "sonar-project.properties").read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    qodana = yaml.safe_load((root / "qodana.yaml").read_text(encoding="utf-8"))
    (skipped,) = [item["paths"] for item in qodana["exclude"] if item["name"] == "All"]

    assert coverage["coverage"]["run"]["source"] == ["src", "deploy"]
    assert coverage["coverage"]["report"]["fail_under"] == 100
    assert {"src", "scripts", "deploy", ".github"} <= set(sonar["sonar.sources"].split(","))
    assert not [
        pattern
        for pattern in sonar["sonar.coverage.exclusions"].split(",")
        if pattern.startswith(("src", "deploy"))
    ]
    assert {"deploy", "scripts", ".agents/hooks.py"} <= set(coverage["mypy"]["files"])
    assert skipped == ["web"]


@pytest.mark.parametrize("name", ["qodana.yaml", "qodana-js.yaml"])
def test_each_language_scan_fails_on_a_critical_or_high_finding(name: str) -> None:
    configuration = yaml.safe_load((TESTS.parent / name).read_text(encoding="utf-8"))

    assert configuration["failureConditions"]["severityThresholds"] == {"critical": 0, "high": 0}


@pytest.mark.parametrize("name", ["qodana.yaml", "qodana-js.yaml"])
def test_each_language_scan_enables_dependency_vulnerability_inspections(name: str) -> None:
    configuration = yaml.safe_load((TESTS.parent / name).read_text(encoding="utf-8"))

    assert any(
        inspection.get("inspection") == "VulnerableLibrariesLocal"
        and inspection.get("enabled") is True
        for inspection in configuration["profile"]["inspections"]
    )


def test_the_web_scan_adds_defect_inspections_to_the_recommended_profile_not_style_groups() -> None:
    root = TESTS.parent
    configuration = yaml.safe_load((root / "qodana-js.yaml").read_text(encoding="utf-8"))
    profile_inspections = configuration["profile"]["inspections"]
    enabled = [item for item in profile_inspections if item.get("enabled")]
    groups = {item["group"] for item in enabled if "group" in item}
    inspections = {item["inspection"] for item in enabled if "inspection" in item}

    assert configuration["profile"]["base"]["name"] == "qodana.recommended"
    assert "category:JavaScript and TypeScript" not in groups
    assert (
        not {
            f"category:JavaScript and TypeScript/{name}"
            for name in ("Code style issues", "Function metrics", "Naming conventions")
        }
        & groups
    )
    assert {
        "JSUnresolvedReference",
        "JSValidateTypes",
        "JSCheckFunctionSignatures",
        "JSDeprecatedSymbols",
    } <= inspections
    assert {
        "category:JavaScript and TypeScript/Unused symbols",
        "category:JavaScript and TypeScript/Probable bugs",
        "category:RegExp",
    } <= groups
    assert {"inspection": "RegExpAnonymousGroup", "enabled": False} in profile_inspections
    assert {"inspection": "Eslint", "enabled": False} in profile_inspections
    assert "Eslint" not in inspections
    assert all(item["name"] != "Eslint" for item in configuration.get("include", []))


def test_local_lint_checks_both_eslint_scopes_after_a_web_lint_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = TESTS.parent
    web = root / "web"
    commands: list[tuple[list[str], Path]] = []

    def record(argv: list[str], *, cwd: Path, **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append((argv[argv.index("eslint") :], cwd))
        return subprocess.CompletedProcess(argv, 6 if cwd == web else 0)

    monkeypatch.setattr(subprocess, "run", record)
    monkeypatch.setattr(shutil, "which", lambda name: "npm" if name == "npm" else None)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)

    with pytest.raises(SystemExit) as result:
        run_web_check_script(monkeypatch, "lint")

    assert result.value.code == 6
    assert commands == [
        (["eslint", "."], web),
        (
            [
                "eslint",
                "--config",
                "web/eslint/console-scripts.config.mjs",
                "src/pyracast/regions/static/pyracast",
            ],
            root,
        ),
    ]


def test_guarded_job_states_have_no_raw_status_writes() -> None:
    observed = Counter((w.path, w.scope, w.model, w.state) for w in find_raw_status_writes(TESTS))
    expected = {key: count for key, (count, _reason) in ALLOWLIST.items()}

    assert observed == expected


def test_the_raw_status_ratchet_catches_every_bypass_and_ignores_unguarded_states(
    tmp_path: Path,
) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_bypasses.py").write_text(
        """
from pyracast.metering.models import (
    EpiasJobStatus,
    MeterRequirement,
    OfficialScheduleJob,
    ScheduleDiscoveryJob,
)
from pyracast.notifications.models import NotificationDelivery


def test_flagged(var_state: str, cond: bool) -> None:
    MeterRequirement.objects.filter(pk=1).update(status="completed")
    MeterRequirement.objects.create(status="failed")
    OfficialScheduleJob.objects.get_or_create(pk=1, defaults={"status": EpiasJobStatus.SUCCEEDED})
    OfficialScheduleJob.objects.update_or_create(pk=2, defaults={"status": "awaiting_publication"})
    OfficialScheduleJob.objects.bulk_create([OfficialScheduleJob(status="superseded")])
    ScheduleDiscoveryJob.objects.filter(pk=1).update(**{"status": EpiasJobStatus.SUCCEEDED})
    payload = {"status": "completed"}
    MeterRequirement.objects.filter(pk=2).update(**payload)
    req = MeterRequirement.objects.get(pk=1)
    req.status = "completed"
    req.save(update_fields=("status",))
    other = OfficialScheduleJob.objects.get(pk=1)
    other.save(update_fields=("status",))
    setattr(req, "status", "failed")
    MeterRequirement.objects.filter(pk=3).update(status=var_state)
    MeterRequirement.objects.filter(pk=4).update(status="completed" if cond else "pending")


def test_allowed(cond: bool) -> None:
    NotificationDelivery.objects.filter(pk=1).update(status="sent")
    MeterRequirement.objects.filter(pk=1).update(status="superseded")
    MeterRequirement.objects.create(status="pending")
    OfficialScheduleJob.objects.filter(pk=1).update(status=EpiasJobStatus.FAILED)
    OfficialScheduleJob.objects.create(status="pending" if cond else "running")
    job = OfficialScheduleJob.objects.get(pk=1)
    job.status = EpiasJobStatus.RUNNING
    job.save(update_fields=("status", "available_at"))
    payload = {"status": EpiasJobStatus.PENDING}
    MeterRequirement.objects.filter(pk=2).update(**payload)


def test_allowed_scope_multiplicity() -> None:
    OfficialScheduleJob.objects.filter(pk=1).update(status="superseded")
    OfficialScheduleJob.objects.filter(pk=2).update(status="superseded")
""",
        encoding="utf-8",
    )

    writes = find_raw_status_writes(tests)
    counts = Counter((w.path, w.scope, w.model, w.state) for w in writes)

    flagged = "tests/test_bypasses.py"
    assert not [w for w in writes if w.scope == "test_allowed"]
    assert counts[(flagged, "test_flagged", "MeterRequirement", "completed")] == 4
    assert counts[(flagged, "test_flagged", "MeterRequirement", "failed")] == 2
    assert counts[(flagged, "test_flagged", "MeterRequirement", "<dynamic>")] == 1
    assert counts[(flagged, "test_flagged", "OfficialScheduleJob", "succeeded")] == 1
    assert counts[(flagged, "test_flagged", "OfficialScheduleJob", "awaiting_publication")] == 1
    assert counts[(flagged, "test_flagged", "OfficialScheduleJob", "superseded")] == 1
    assert counts[(flagged, "test_flagged", "OfficialScheduleJob", "<dynamic>")] == 1
    assert counts[(flagged, "test_flagged", "ScheduleDiscoveryJob", "succeeded")] == 1
    assert (
        counts[(flagged, "test_allowed_scope_multiplicity", "OfficialScheduleJob", "superseded")]
        == 2
    )
    allow_one = {
        (flagged, "test_allowed_scope_multiplicity", "OfficialScheduleJob", "superseded"): 1
    }
    multiplicity_only = Counter(
        (w.path, w.scope, w.model, w.state)
        for w in writes
        if w.scope == "test_allowed_scope_multiplicity"
    )
    assert multiplicity_only != allow_one
