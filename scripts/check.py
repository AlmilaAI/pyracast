import argparse
import json
import os
import shlex
import shutil
import sys
import tempfile
import tomllib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psutil
from coverage import CoverageData

if TYPE_CHECKING or __package__:
    from scripts.check_stages import Stage, run_command, run_stages
    from scripts.check_web import web_static_stages
    from scripts.ci_summary import append_summary, literal_markdown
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
    from ci_summary import append_summary, literal_markdown
    from pytest_shard import (
        DURATIONS,
        ShardEvidence,
        downloaded_shards,
        finish_shard,
        parse_shard,
        validate_shards,
    )

REPORT_FILES = ("coverage.xml", "test-results.json", "test-durations.json")
REFRESH = "Refresh tests/support/test-durations.json from this run's test-durations artifact."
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
    parser.add_argument("--parts", type=int, help="the part count --combine-shards expects")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--static-only", action="store_true", help="skip pytest")
    scope.add_argument("--tests-only", action="store_true", help="run only pytest")
    args = parser.parse_args(argv[:split])
    if args.combine_shards and (args.static_only or args.tests_only or pytest_arguments):
        parser.error("--combine-shards takes no stage selection or pytest arguments")
    if bool(args.combine_shards) != (args.parts is not None):
        parser.error("--combine-shards and --parts go together")
    if args.parts is not None and args.parts < 2:
        parser.error("--parts must be at least 2")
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


def collect_slice(output: Path, root: Path, environment: dict[str, str], number: str) -> int:
    command = [
        sys.executable,
        "-m",
        "pytest",
        "-p",
        "scripts.pytest_inventory",
        "--collect-only",
        # Nothing runs, so no assertion needs the rewriting that explains its failure.
        "--assert=plain",
        "-n",
        "0",
        "--no-cov",
    ]
    return run_stages(
        [Stage(f"collect tests {number}", command)],
        root,
        environment
        | {"PYRACAST_TEST_INVENTORY": str(output), "PYRACAST_TEST_INVENTORY_SLICE": number},
    )


def collect_tests(directory: Path, root: Path, environment: dict[str, str]) -> int:
    """Write the tests of the whole suite, one file for each processor's slice of the modules."""
    if result := run_stages([CATALOGS], root, environment):
        return result
    count = os.process_cpu_count() or 1
    with ThreadPoolExecutor(count) as pool:
        codes = pool.map(
            lambda index: collect_slice(
                directory / f"{index}.json", root, environment, f"{index}/{count}"
            ),
            range(1, count + 1),
        )
        return next(filter(None, codes), 0)


def independent_inventory(root: Path, environment: dict[str, str]) -> list[str] | None:
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary).resolve()
        if collect_tests(directory, root, environment):
            return None
        slices: list[object] = [
            json.loads(path.read_text(encoding="utf-8")) for path in directory.glob("*.json")
        ]
    expected: list[str] = []
    for nodes in slices:
        if not isinstance(nodes, list) or not all(isinstance(node, str) for node in nodes):
            raise ValueError("Invalid independent test collection")
        expected.extend(nodes)
    return sorted(expected)


def combine_stage(files: list[Path]) -> Stage:
    command = [sys.executable, "-m", "coverage", "combine", "--keep", *map(str, files)]
    return Stage("coverage combine", command)


def xml_stage() -> Stage:
    return Stage("coverage xml", [sys.executable, "-m", "coverage", "xml", "--fail-under=0"])


def floor_stage(floor: int) -> Stage:
    return Stage(
        "coverage report", [sys.executable, "-m", "coverage", "report", f"--fail-under={floor}"]
    )


def write_step_output(environment: dict[str, str], name: str, value: object) -> None:
    if output := environment.get("GITHUB_OUTPUT"):
        with Path(output).open("a", encoding="utf-8") as stream:
            stream.write(f"{name}={value}\n")


def write_json(path: Path, content: object) -> None:
    path.write_text(json.dumps(content, indent=2) + "\n", encoding="utf-8")


def covered_percent(root: Path, environment: dict[str, str]) -> str:
    command = [sys.executable, "-m", "coverage", "report", "--format=total", "--fail-under=0"]
    return run_command(command, root, environment, capture=True).stdout.strip()


def balance_lines(
    evidence: ShardEvidence, table: Path, test_limit: float | None, *, passed: bool
) -> list[str]:
    seconds = [part.seconds for part in evidence.parts]
    lines = [f"Part {part.index}: {part.seconds:.0f} s" for part in evidence.parts]
    if passed:
        measured = json.loads(table.read_text(encoding="utf-8")) if table.is_file() else {}
        modules = {node.split("::", 1)[0] for node in evidence.collected}
        unmeasured = sorted(modules - measured.keys())
        if max(seconds) > 1.1 * min(seconds) or unmeasured:
            lines.append(REFRESH)
        if unmeasured:
            lines.append(f"Not in the table: {', '.join(unmeasured)}")
    if test_limit is not None:
        lines.extend(
            f"{node} took {result['seconds']:.0f} s, "
            f"more than two thirds of the {test_limit:g}-s test limit."
            for node, result in sorted(evidence.results.items())
            if result["outcome"] == "passed" and result["seconds"] > test_limit * 2 / 3
        )
    return lines


def report_lines(lines: list[str], environment: dict[str, str]) -> None:
    print("\n".join(lines), flush=True)
    append_summary(
        environment.get("GITHUB_STEP_SUMMARY"),
        "Python coverage",
        [f"- {literal_markdown(line)}" for line in lines],
    )


def shard_evidence(
    artifacts: Path, count: int, root: Path, environment: dict[str, str]
) -> ShardEvidence | None:
    outputs = downloaded_shards(artifacts.resolve(), count)
    inventory = None
    if outputs:
        inventory = independent_inventory(root, environment)
        if inventory is None:
            return None
    return validate_shards(outputs, count, durations=root / DURATIONS, inventory=inventory)


def combine_shards(
    artifacts: Path,
    count: int,
    floor: int,
    test_limit: float | None,
    root: Path,
    environment: dict[str, str],
) -> int:
    for name in REPORT_FILES:
        (root / name).unlink(missing_ok=True)
    try:
        evidence = shard_evidence(artifacts, count, root, environment)
    except (ValueError, OSError) as error:
        print(f"Invalid test shards: {error}", file=sys.stderr)
        return 2
    if evidence is None:
        return 2
    if evidence.incomplete:
        report_lines(
            [
                f"Python coverage not measured: part {index} is incomplete ({reason})."
                for index, reason in sorted(evidence.incomplete.items())
            ],
            environment,
        )
        return 1
    failures = evidence.failures
    with tempfile.TemporaryDirectory() as temporary:
        coverage_environment = environment | {"COVERAGE_FILE": str(Path(temporary) / ".coverage")}
        if result := run_stages([combine_stage(evidence.files)], root, coverage_environment):
            return result
        with ThreadPoolExecutor() as pool:
            reported, verdict = pool.map(
                lambda stage: run_stages([stage], root, coverage_environment),
                (xml_stage(), floor_stage(floor)),
            )
        if reported:
            return reported
        write_json(root / "test-results.json", dict(sorted(evidence.results.items())))
        write_step_output(environment, "failed-tests", len(failures))
        if not failures:
            # A failed or bounded test's time is not its healthy time.
            write_json(root / "test-durations.json", evidence.durations())
        lines: list[str] = []
        if failures:
            total = covered_percent(root, coverage_environment)
            lines.append(f"Python coverage {total} %, measured while {len(failures)} tests failed.")
            lines.extend(f"{node} [{outcome}]" for node, outcome in failures.items())
    lines.extend(balance_lines(evidence, root / DURATIONS, test_limit, passed=not failures))
    report_lines(lines, environment)
    return verdict or int(bool(failures))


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


def per_test_limit(settings: dict[str, Any]) -> float | None:
    value = settings["tool"].get("pytest", {}).get("timeout")
    limit = float(value) if value else 0.0
    # pytest-timeout bounds a test only when its timeout is above zero.
    return limit if limit > 0 else None


def main(argv: list[str] | None = None) -> int:
    args, pytest_arguments = arguments(argv)
    root = Path(__file__).resolve().parents[1]
    with (root / "pyproject.toml").open("rb") as stream:
        settings = tomllib.load(stream)
    coverage = settings["tool"]["coverage"]
    coverage_floor = coverage["report"]["fail_under"]
    environment = os.environ.copy()
    # A cache shared by checkouts reports one branch's errors on another.
    environment["MYPY_CACHE_DIR"] = str(root / ".mypy_cache")
    if args.combine_shards:
        return combine_shards(
            args.combine_shards,
            args.parts,
            coverage_floor,
            per_test_limit(settings),
            root,
            environment,
        )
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
