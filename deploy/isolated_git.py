import os
import shutil
import subprocess
from pathlib import Path

# Both calls of one release scope decision must finish inside its one-minute step limit.
TIMEOUT_SECONDS = 25


def git(root: Path, *arguments: str) -> str:
    """The output of git on root, read with no GIT_ variable and no user or system configuration."""
    executable = shutil.which("git")
    if executable is None:
        raise FileNotFoundError("git")
    inherited = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    result = subprocess.run(  # noqa: S603 -- Resolved git executable; arguments are validated SHAs.
        [executable, "-C", str(root), *arguments],
        capture_output=True,
        check=True,
        timeout=TIMEOUT_SECONDS,
        env={**inherited, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
    )
    return result.stdout.decode("utf-8")
