import os
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path

GIT = shutil.which("git")
IDENTITY = ("-c", "user.name=Test", "-c", "user.email=test@example.invalid")
# Git reads the default ignore and attributes files under XDG_CONFIG_HOME without any config.
NO_USER_FILES = ("-c", "core.excludesFile=/dev/null", "-c", "core.attributesFile=/dev/null")
NO_CONFIGURATION_FILES = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


def git(
    repository: Path,
    *arguments: str,
    environment: Mapping[str, str] | None = None,
    check: bool = True,
) -> str:
    assert GIT is not None
    # GIT_DIR and similar variables exported to hooks would redirect git to another repository.
    inherited = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    result = subprocess.run(  # noqa: S603 -- Resolved git executable on a test repository.
        [GIT, "-C", str(repository), *IDENTITY, *NO_USER_FILES, *arguments],
        check=check,
        capture_output=True,
        text=True,
        env={**inherited, **NO_CONFIGURATION_FILES, **(environment or {})},
        timeout=60,
    )
    return result.stdout.strip()
