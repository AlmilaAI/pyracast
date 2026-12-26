# /// script
# requires-python = "==3.15.2"
# dependencies = []
# ///
import argparse
import os
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING or __package__:
    from scripts.check_stages import Stage, run_stages
else:
    from check_stages import Stage, run_stages

WEB = Path("web")


def lint_stages(npm: str) -> list[Stage]:
    exec_args = ["exec", "--offline", "--no", "--", "eslint"]
    return [
        Stage("web ESLint", [npm, *exec_args, "."], WEB),
        Stage(
            "console ESLint",
            [
                npm,
                "--prefix",
                str(WEB),
                *exec_args,
                "--config",
                "web/eslint/console-scripts.config.mjs",
                "src/pyracast/regions/static/pyracast",
            ],
        ),
    ]


def typecheck_stages(npm: str) -> list[Stage]:
    exec_args = [npm, "exec", "--offline", "--no", "--"]
    typegen = Stage("Next type generation", [*exec_args, "next", "typegen"], WEB)
    return [
        typegen,
        Stage("web TypeScript", [*exec_args, "tsc", "--noEmit"], WEB, (typegen.name,)),
    ]


def web_static_stages(npm: str) -> list[Stage]:
    build = Stage("web build", [npm, "run", "build"], WEB)
    return [
        Stage("web formatting", [npm, "run", "format:check"], WEB),
        *lint_stages(npm),
        *typecheck_stages(npm),
        Stage("web Knip", [npm, "run", "knip"], WEB),
        Stage("content tool tests", [npm, "run", "test:content"], WEB),
        build,
        Stage("web bundle budget", [npm, "run", "budget"], WEB, (build.name,)),
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("lint", "typecheck", "static", "test", "test:coverage"))
    parser.add_argument("suite_arguments", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    suite_mode = args.mode in {"test", "test:coverage"}
    if args.suite_arguments and not suite_mode:
        parser.error("Only test modes take extra arguments")
    if not (npm := shutil.which("npm")):
        parser.error("npm is missing from PATH")

    if args.mode == "lint":
        stages = lint_stages(npm)
    elif args.mode == "typecheck":
        stages = typecheck_stages(npm)
    else:
        stages = web_static_stages(npm)
        if suite_mode:
            command = [npm, "run", args.mode]
            if args.suite_arguments:
                command.extend(("--", *args.suite_arguments))
            stages.append(Stage(f"web {args.mode}", command, WEB))

    root = Path(__file__).resolve().parents[1]
    return run_stages(stages, root, os.environ.copy())


if __name__ == "__main__":
    raise SystemExit(main())
