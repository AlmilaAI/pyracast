from pathlib import Path


def link(target: Path, at: Path) -> None:
    at.symlink_to(target, target_is_directory=True)


def unlink(at: Path) -> None:
    at.unlink()
