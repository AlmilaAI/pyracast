import argparse
import json
import os
import shlex
import shutil
import sys
import tempfile
import tomllib
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psutil
from coverage import CoverageData

if TYPE_CHECKING or __package__:
    from scripts.check_stages import Stage, run_command, run_stages
    from scripts.check_web import web_static_stages
    from scripts.pytest_shard import (
        DURATIONS,
        ShardEvidence,
        downloaded_shards,
        finish_shard,
        parse_shard,
        validate_shards,
    )
else:
    from check_stages import Stage, run_command, run_stages
    from check_web import web_static_stages
    from pytest_shard import (
        DURATIONS,
        ShardEvidence,
        downloaded_shards,
        finish_shard,
        parse_shard,
        validate_shards,
    )

XDIST_WORKERS = "PYTEST_XDIST_AUTO_NUM_WORKERS"
# Each worker runs its own interpreter and test database; the cap bounds peak memory on 16 GB hosts.
MAX_XDIST_WORKERS = 6


def xdist_workers(environment: dict[str, str]) -> str:
    if explicit := environment.get(XDIST_WORKERS):
        # xdist ignores a value int() rejects and falls back to every physical core.
        try:
            int(explicit)
        except ValueError:
            raise ValueError(f"{XDIST_WORKERS} must be an integer, got {explicit!r}") from None
        return explicit
    cores = psutil.cpu_count(logical=False) or os.cpu_count() or 1
    return str(min(cores, MAX_XDIST_WORKERS))


CATALOGS = Stage("compile translations", [sys.executable, "scripts/translations.py"])
WEB_DEPENDENCIES = "web dependencies"


def arguments(argv: list[str] | None) -> tuple[argparse.Namespace, list[str]]:
    argv = sys.argv[1:] if argv is None else argv
    split = argv.index("--") if "--" in argv else len(argv)
    pytest_arguments = argv[split + 1 :]
    parser = argparse.ArgumentParser(
        usage="%(prog)s [options] [-- PYTEST_ARGUMENTS...]",
        epilog="Arguments after -- are passed to pytest.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--shard")
    mode.add_argument("--combine-shards", type=Path)
    mode.add_argument("--changed-coverage", action="store_true")
    parser.add_argument("--base")
    parser.add_argument("--shard-output", type=Path)
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--static-only", action="store_true", help="skip pytest")
    scope.add_argument("--tests-only", action="store_true", help="run only pytest")
    args = parser.parse_args(argv[:split])
    if args.combine_shards and (args.static_only or args.tests_only or pytest_arguments):
        parser.error("--combine-shards takes no stage selection or pytest arguments")
    if args.changed_coverage and (
        args.static_only
        or args.tests_only
        or not any(
            not value.startswith("-") and Path(value.split("::", 1)[0]).exists()
            for value in pytest_arguments
        )
    ):
        parser.error("--changed-coverage requires pytest arguments after -- naming a test path")
    if args.base and not args.changed_coverage:
        parser.error("--base requires --changed-coverage")
    if args.static_only and (args.shard or pytest_arguments):
        parser.error("--static-only takes no --shard or pytest arguments")
    if args.shard:
        try:
            parse_shard(args.shard)
        except ValueError as error:
            parser.error(str(error))
        if args.shard_output is None:
            parser.error("--shard requires --shard-output")
    elif args.shard_output is not None:
        parser.error("--shard-output requires --shard")
    return args, pytest_arguments


def web_npm(root: Path) -> str | None:
    if not (root / "web" / "node_modules").is_dir():
        return None
    if npm := shutil.which("npm"):
        return npm
    raise FileNotFoundError(
        "web/node_modules exists but npm is missing from PATH; install Node.js or remove "
        "web/node_modules."
    )


def python_static_stages() -> list[Stage]:
    return [
        Stage("ruff format", [sys.executable, "-m", "ruff", "format", "--check", "."]),
        Stage(
            "ruff check", [sys.executable, "-m", "ruff", "check", "--output-format", "concise", "."]
        ),
        Stage("mypy", [sys.executable, "-m", "mypy"]),
        Stage("translations", [sys.executable, "scripts/translations.py", "--check"]),
        Stage("ER diagram", [sys.executable, "scripts/generate_er_diagram.py", "--check"]),
        Stage(
            "migrations",
            [
                sys.executable,
                "-m",
                "django",
                "makemigrations",
                "--settings=pyracast.settings",
                "--check",
                "--dry-run",
            ],
        ),
        Stage(
            "django check",
            [sys.executable, "-m", "django", "check", "--settings=pyracast.settings"],
        ),
    ]


def web_gate_stages(
    root: Path, environment: dict[str, str]
) -> tuple[list[Stage], dict[str, str | None]]:
    hosted = environment.get("GITHUB_ACTIONS") == "true"
    outcome = environment.get("PYRACAST_WEB_DEPENDENCIES")
    npm = None
    problem = None
    if hosted and outcome != "success":
        problem = f"npm install must succeed on GitHub Actions (outcome: {outcome!r})."
    else:
        try:
            npm = web_npm(root)
        except FileNotFoundError as error:
            problem = str(error)
        if hosted and npm is None and problem is None:
            problem = "web/node_modules is missing after npm install."
    if npm is None and problem is None:
        print(
            "SKIPPED web: web/node_modules is missing; run `npm --prefix web ci "
            "--ignore-scripts` to include the API schema and web static checks.",
            flush=True,
        )
        return [], {}
    stages = [
        Stage("API schema", [sys.executable, "scripts/generate_api_schema.py", "--check"]),
        *web_static_stages(npm or "npm"),
    ]
    return [replace(stage, requires=(WEB_DEPENDENCIES, *stage.requires)) for stage in stages], {
        WEB_DEPENDENCIES: problem
    }


def pytest_addopts_without_reports(settings: dict[str, Any]) -> str:
    options = [
        option
        for option in settings["tool"]["pytest"]["addopts"]
        if not option.startswith("--cov-report")
    ]
    return f"addopts={shlex.join(options)}"


def pytest_stage(
    args: argparse.Namespace,
    settings: dict[str, Any],
    coverage_floor: int,
    pytest_arguments: list[str],
) -> Stage:
    if not args.shard:
        command = [
            sys.executable,
            "-m",
            "pytest",
            "-n",
            "auto",
            f"--cov-fail-under={coverage_floor}",
        ]
        return Stage("pytest", [*command, *pytest_arguments], requires=(CATALOGS.name,))
    # Partial measurements are gated only after every shard is combined at the shared floor.
    command = [
        sys.executable,
        "-m",
        "pytest",
        "-p",
        "scripts.pytest_shard",
        "-n",
        "auto",
        "-o",
        pytest_addopts_without_reports(settings),
        "--cov-report=",
        "--cov-fail-under=0",
    ]
    return Stage("pytest", [*command, *pytest_arguments], requires=(CATALOGS.name,))


def collect_tests(output: Path, root: Path, environment: dict[str, str]) -> int:
    command = [
        sys.executable,
        "-m",
        "pytest",
        "-p",
        "scripts.pytest_inventory",
        "--collect-only",
        "-n",
        "0",
        "--no-cov",
    ]
    return run_stages(
        [CATALOGS, Stage("collect tests", command, requires=(CATALOGS.name,))],
        root,
        environment | {"PYRACAST_TEST_INVENTORY": str(output.resolve())},
    )


def independent_inventory(root: Path, environment: dict[str, str]) -> list[str] | None:
    with tempfile.TemporaryDirectory() as temporary:
        inventory = Path(temporary) / "inventory.json"
        if collect_tests(inventory, root, environment):
            return None
        expected: object = json.loads(inventory.read_text(encoding="utf-8"))
    if not isinstance(expected, list) or not all(isinstance(node, str) for node in expected):
        raise ValueError("Invalid independent test collection")
    return expected


def coverage_stages(files: list[Path], floor: int) -> list[Stage]:
    coverage = [sys.executable, "-m", "coverage"]
    return [
        Stage("coverage combine", [*coverage, "combine", "--keep", *map(str, files)]),
        Stage(
            "coverage report",
            [*coverage, "report", f"--fail-under={floor}"],
            requires=("coverage combine",),
        ),
        Stage("coverage xml", [*coverage, "xml"], requires=("coverage report",)),
    ]


def write_run_records(root: Path, evidence: ShardEvidence) -> None:
    for filename, content in (
        ("test-results.json", dict(sorted(evidence.results.items()))),
        ("test-durations.json", evidence.durations()),
    ):
        (root / filename).write_text(json.dumps(content, indent=2) + "\n", encoding="utf-8")


def combine_shards(artifacts: Path, floor: int, root: Path, environment: dict[str, str]) -> int:
    try:
        (root / "coverage.xml").unlink(missing_ok=True)
        outputs = downloaded_shards(artifacts.resolve())
        inventory = independent_inventory(root, environment)
        if inventory is None:
            return 2
        evidence = validate_shards(outputs, durations=root / DURATIONS, inventory=inventory)
    except (ValueError, OSError) as error:
        print(f"Invalid test shards: {error}", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory() as temporary:
        if result := run_stages(
            coverage_stages(evidence.files, floor),
            root,
            environment | {"COVERAGE_FILE": str(Path(temporary) / ".coverage")},
        ):
            return result
    write_run_records(root, evidence)
    return 0


def changed_python_files(
    root: Path, base: str, sources: list[str], environment: dict[str, str]
) -> list[str]:
    def git(*git_args: str) -> str:
        result = run_command(["git", *git_args], root, environment, capture=True)
        if result.returncode:
            raise ValueError(result.stderr.strip())
        return result.stdout

    if base.startswith("-"):
        raise ValueError("The base must be a Git ref")
    merge_base = git("merge-base", "HEAD", base).strip()
    tracked = git("diff", "--name-only", "--diff-filter=ACMRT", "-z", merge_base, "--")
    untracked = git("ls-files", "--others", "--exclude-standard", "-z")
    return sorted(
        name
        for name in set(tracked.split("\0")) | set(untracked.split("\0"))
        if name.endswith(".py")
        and any(Path(name).is_relative_to(source) for source in sources)
        and (root / name).is_file()
    )


def changed_coverage(
    root: Path,
    base: str,
    settings: dict[str, Any],
    pytest_arguments: list[str],
    environment: dict[str, str],
) -> int:
    coverage = settings["tool"]["coverage"]
    try:
        files = changed_python_files(root, base, coverage["run"]["source"], environment)
    except (OSError, ValueError) as error:
        print(f"Could not determine changed Python files: {error}", file=sys.stderr)
        return 2
    if not files:
        print("No changed Python files under the coverage source.", flush=True)
        test = [sys.executable, "-m", "pytest", "-n", "auto", "--no-cov", *pytest_arguments]
        return run_stages(
            [CATALOGS, Stage("pytest", test, requires=(CATALOGS.name,))], root, environment
        )
    test = [
        sys.executable,
        "-m",
        "pytest",
        "-n",
        "auto",
        "-o",
        pytest_addopts_without_reports(settings),
        "--cov-report=",
        "--cov-fail-under=0",
        *pytest_arguments,
    ]
    floor = coverage["report"]["fail_under"]
    with tempfile.TemporaryDirectory() as temporary:
        data_file = Path(temporary) / "changed.dat"
        environment = environment | {"COVERAGE_FILE": str(data_file)}
        if result := run_stages(
            [CATALOGS, Stage("pytest", test, requires=(CATALOGS.name,))], root, environment
        ):
            return result
        data = CoverageData(basename=str(data_file), read_only=True)
        try:
            data.read()
            measured = {(root / name).resolve(): name for name in data.measured_files()}
            if measured and not data.has_arcs():
                print("Changed coverage requires branch coverage data.", file=sys.stderr)
                return 1
        finally:
            data.close(force=True)
        selected = {name: measured.get((root / name).resolve()) for name in files}
        missing = [name for name, measured_name in selected.items() if measured_name is None]
        for name in missing:
            print(f"{name}: 0% (no measured coverage)", flush=True)
        report = [
            sys.executable,
            "-m",
            "coverage",
            "report",
            f"--fail-under={floor}",
            *(measured_name or str(Path(name)) for name, measured_name in selected.items()),
        ]
        result = run_stages([Stage("changed coverage", report)], root, environment)
        return int(bool(result or missing))


def finished_part(code: int, shard_output: Path | None) -> int:
    if shard_output is None or (code and not any(shard_output.glob("collection-*.json"))):
        return code
    try:
        finish_shard(shard_output)
    except ValueError as error:
        print(f"Python part not finished: {error}", file=sys.stderr)
        return 2
    return code


def main(argv: list[str] | None = None) -> int:
    args, pytest_arguments = arguments(argv)
    root = Path(__file__).resolve().parents[1]
    with (root / "pyproject.toml").open("rb") as stream:
        settings = tomllib.load(stream)
    coverage = settings["tool"]["coverage"]
    coverage_floor = coverage["report"]["fail_under"]
    environment = os.environ.copy()
    if args.combine_shards:
        return combine_shards(args.combine_shards, coverage_floor, root, environment)
    if not args.static_only:
        try:
            environment[XDIST_WORKERS] = xdist_workers(environment)
        except ValueError as error:
            print(error, file=sys.stderr)
            return 2
        print(f"pytest-xdist workers: {environment[XDIST_WORKERS]}", flush=True)
    if args.changed_coverage:
        return changed_coverage(
            root, args.base or "origin/main", settings, pytest_arguments, environment
        )
    stages: list[Stage] = []
    inputs: dict[str, str | None] = {}
    if not args.tests_only:
        web_stages, inputs = web_gate_stages(root, environment)
        stages = [*python_static_stages(), *web_stages]
    if not args.static_only:
        stages += [CATALOGS, pytest_stage(args, settings, coverage_floor, pytest_arguments)]
    shard_output: Path | None = None
    if args.shard:
        shard_output = args.shard_output.resolve()
        shard_output.mkdir(parents=True, exist_ok=False)
        environment.update(
            PYRACAST_TEST_SHARD=args.shard,
            PYRACAST_TEST_SHARD_OUTPUT=str(shard_output),
            COVERAGE_FILE=str(shard_output / "coverage.dat"),
        )
    return finished_part(run_stages(stages, root, environment, inputs=inputs), shard_output)


if __name__ == "__main__":
    raise SystemExit(main())
