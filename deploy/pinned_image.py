import argparse
import re
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import NamedTuple

FROM_LINE = re.compile(
    r"FROM\s+(?:--platform=\S+\s+)?(?P<image>\S+)(?:\s+AS\s+(?P<stage>\S+))?\s*",
    re.IGNORECASE,
)
REFERENCE = re.compile(
    r"(?P<name>[a-z0-9._/-]+):(?P<tag>[\w.-]+)@(?P<digest>sha256:[0-9a-f]{64})", re.ASCII
)


class UnpinnedImageError(ValueError):
    pass


class PinnedImage(NamedTuple):
    name: str
    tag: str
    digest: str

    @property
    def reference(self) -> str:
        return f"{self.name}:{self.tag}@{self.digest}"

    @property
    def release(self) -> str:
        return self.tag.partition("-")[0]


class _Base(NamedTuple):
    image: str
    stage: str | None


def _bases(dockerfile: Path) -> list[_Base]:
    bases = []
    for line in dockerfile.read_text(encoding="utf-8").splitlines():
        found = FROM_LINE.fullmatch(line.strip())
        if found is not None:
            stage = found["stage"]
            bases.append(_Base(found["image"], stage.lower() if stage else None))
    return bases


def _external(bases: Sequence[_Base]) -> list[_Base]:
    earlier: set[str] = set()
    external = []
    for base in bases:
        if base.image != "scratch" and base.image.lower() not in earlier:
            external.append(base)
        if base.stage:
            earlier.add(base.stage)
    return external


def _refuse_duplicate_stages(dockerfile: Path, bases: Sequence[_Base]) -> None:
    named = Counter(base.stage for base in bases if base.stage)
    for name, count in named.items():
        if count > 1:
            raise UnpinnedImageError(f"{dockerfile} names stage {name} twice.")


def _chosen(dockerfile: Path, stage: str | None) -> _Base:
    bases = _bases(dockerfile)
    _refuse_duplicate_stages(dockerfile, bases)
    external = _external(bases)
    if stage is None:
        if len(external) != 1:
            raise UnpinnedImageError(
                f"{dockerfile} has {len(external)} external FROM lines; name the stage to read."
            )
        return external[0]
    named = [base for base in bases if base.stage == stage.lower()]
    if not named:
        raise UnpinnedImageError(f"{dockerfile} has no stage {stage}.")
    if named[0] not in external:
        raise UnpinnedImageError(
            f"Stage {stage} of {dockerfile} is not built from an external image."
        )
    return named[0]


def pinned_image(dockerfile: Path, image: str, stage: str | None = None) -> PinnedImage:
    base = _chosen(dockerfile, stage)
    found = REFERENCE.fullmatch(base.image)
    if found is None:
        raise UnpinnedImageError(f"{dockerfile} names {base.image}, which is not pinned by digest.")
    if found["name"] != image:
        raise UnpinnedImageError(f"{dockerfile} names {found['name']}, expected {image}.")
    return PinnedImage(found["name"], found["tag"], found["digest"])


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Print the digest-pinned base image of a Dockerfile."
    )
    parser.add_argument("dockerfile", type=Path)
    parser.add_argument("image", help="The expected image name, such as python or node.")
    parser.add_argument("--stage", help="The stage whose FROM line to read.")
    parser.add_argument(
        "--release", action="store_true", help="Print the release, the tag up to its first '-'."
    )
    options = parser.parse_args(arguments)
    try:
        pinned = pinned_image(options.dockerfile, options.image, options.stage)
    except (OSError, UnpinnedImageError) as error:
        parser.exit(2, f"{error}\n")
    print(pinned.release if options.release else pinned.reference)
    return 0


if __name__ == "__main__":
    sys.exit(main())
