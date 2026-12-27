import argparse
import re
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deploy.isolated_git import git

# Paths that no image, release bundle, release step or runtime reads. An entry ending in "/**"
# covers its directory; any other entry matches only that exact path.
ALLOWLIST = (
    "docs/**",
    "tests/**",
    "scripts/**",
    "web/tests/**",
    "web/integration/**",
    "web/production-tests/**",
    ".agents/**",
    "AGENTS.md",
    "CLAUDE.md",
    ".claude/settings.json",
    ".codex/hooks.json",
    ".github/dependabot.yml",
    "qodana.yaml",
    "qodana-js.yaml",
    "sonar-project.properties",
    ".gitignore",
    "web/.gitignore",
    "web/.prettierignore",
)
SHA = re.compile(r"[0-9a-f]{40}")


@dataclass(frozen=True)
class Decision:
    release: bool
    reason: str


def _matches(path: str, entry: str) -> bool:
    if entry.endswith("/**"):
        return path.startswith(entry.removesuffix("**"))
    return path == entry


def unshipped(path: str) -> bool:
    return any(_matches(path, entry) for entry in ALLOWLIST)


def _is_ancestor(root: Path, ancestor: str, descendant: str) -> bool:
    try:
        git(root, "merge-base", "--is-ancestor", ancestor, descendant)
    except subprocess.CalledProcessError as error:
        if error.returncode != 1:
            raise
        return False
    return True


def _changed_paths(root: Path, base: str, head: str) -> list[str]:
    # Every commit counts, not their sum: the release of a commit that this head reverts may still
    # run, and only a deployment of this head then keeps it out of production.
    changed = git(
        root, "log", "--format=", "--name-only", "--no-renames", "-m", "-z", f"{base}..{head}"
    )
    return sorted({path for path in changed.split("\0") if path})


def decide(deployed_sha: str, head_sha: str, root: Path) -> Decision:
    if not SHA.fullmatch(deployed_sha):
        return Decision(True, "No usable deployed commit was found.")
    if not SHA.fullmatch(head_sha):
        return Decision(True, "The authorized commit is not a full SHA.")
    try:
        if not _is_ancestor(root, deployed_sha, head_sha):
            return Decision(True, f"The deployed commit {deployed_sha} is not an ancestor.")
        paths = _changed_paths(root, deployed_sha, head_sha)
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError) as error:
        return Decision(True, f"Git could not compare the commits: {error}")
    if not paths:
        return Decision(True, f"No change since {deployed_sha}; releasing it again.")
    released = [path for path in paths if not unshipped(path)]
    if released:
        listed = ", ".join(released[:10])
        return Decision(
            True,
            f"{len(released)} changed paths since {deployed_sha} lie outside the unshipped "
            f"allowlist, including {listed}.",
        )
    return Decision(
        False, f"Nothing to release: changes since {deployed_sha} touch only unshipped paths."
    )


def sparse_patterns(entries: Sequence[str]) -> list[str]:
    excluded = [
        f"!/{entry.removesuffix('**')}" if entry.endswith("/**") else f"!/{entry}"
        for entry in entries
    ]
    return ["/*", *excluded]


def main(arguments: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["sparse-patterns"])
    parser.parse_args(arguments)
    print("\n".join(sparse_patterns(ALLOWLIST)))


if __name__ == "__main__":
    main()
