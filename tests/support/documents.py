import os
import shutil
import subprocess
from collections.abc import Iterable
from fnmatch import fnmatchcase
from functools import cache
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[2]
GIT = shutil.which("git")
DOCUMENT_PATTERNS = (
    "README.md",
    "AGENTS.md",
    "content/README.md",
    "docs/**/*.md",
    ".agents/skills/*/SKILL.md",
    "tests/fixtures/**/README.md",
)


@cache
def _ignore_rules(directory: PurePosixPath) -> tuple[tuple[bool, bool, tuple[str, ...]], ...]:
    """(negated, anchored, segments) of the `.gitignore` in a repository directory."""
    file = ROOT / directory / ".gitignore"
    if not file.is_file():
        return ()
    rules = []
    for line in file.read_text(encoding="utf-8").splitlines():
        pattern = line.strip()
        if not pattern or pattern.startswith("#"):
            continue
        negated = pattern.startswith("!")
        pattern = pattern.removeprefix("!").rstrip("/")
        anchored = "/" in pattern
        rules.append((negated, anchored, tuple(pattern.lstrip("/").split("/"))))
    return tuple(rules)


def is_ignored(relative: PurePosixPath) -> bool:
    """Git's rule without `**`: the last matching pattern wins and nothing under an ignored
    directory comes back."""
    parts = relative.parts
    for end in range(1, len(parts) + 1):
        ignored = False
        for start in range(end):
            for negated, anchored, segments in _ignore_rules(PurePosixPath(*parts[:start])):
                candidate = parts[start:end]
                if anchored:
                    matches = len(segments) == len(candidate) and all(
                        fnmatchcase(name, segment)
                        for name, segment in zip(candidate, segments, strict=True)
                    )
                else:
                    matches = fnmatchcase(candidate[-1], segments[0])
                if matches:
                    ignored = not negated
        if ignored:
            return True
    return False


def documentation(paths: Iterable[str]) -> tuple[str, ...]:
    return tuple(
        sorted(
            path
            for path in paths
            if any(PurePosixPath(path).full_match(pattern) for pattern in DOCUMENT_PATTERNS)
            and not is_ignored(PurePosixPath(path))
        )
    )


def tracked() -> list[str]:
    """Paths in the git index; one deleted but not yet staged is left out."""
    assert GIT is not None
    # GIT_DIR and similar variables exported to hooks would redirect git to another repository.
    environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    listed = subprocess.run(  # noqa: S603 -- Resolved git executable on this repository.
        [GIT, "-C", str(ROOT), "ls-files", "-z"],
        check=True,
        capture_output=True,
        encoding="utf-8",
        env=environment,
    ).stdout
    return [path for path in listed.split("\0") if path and (ROOT / path).is_file()]


DOCUMENTS = documentation(tracked())
