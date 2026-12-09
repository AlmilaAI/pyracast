import re
import subprocess
import sys
from pathlib import Path

import pytest

from deploy.pinned_image import PinnedImage, UnpinnedImageError, main, pinned_image

ROOT = Path(__file__).resolve().parents[1]
DIGEST = "sha256:" + "a" * 64
PINNED_FROM = re.compile(r"^FROM (\S+@sha256:[0-9a-f]{64}) AS base$", re.MULTILINE)


def dockerfile(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "Dockerfile"
    path.write_text(text, encoding="utf-8")
    return path


def base_reference(path: Path) -> str:
    found = PINNED_FROM.search(path.read_text(encoding="utf-8"))
    assert found is not None
    return found[1]


def test_the_python_base_is_read_from_its_stage_of_the_multistage_backend_dockerfile() -> None:
    image = pinned_image(ROOT / "Dockerfile", "python", "base")

    assert image.name == "python"
    assert image.reference == base_reference(ROOT / "Dockerfile")
    assert re.fullmatch(r"3\.\d+\.\d+", image.release)


def test_the_node_base_is_read_from_its_stage_of_the_web_dockerfile() -> None:
    image = pinned_image(ROOT / "web" / "Dockerfile", "node", "base")

    assert image.reference == base_reference(ROOT / "web" / "Dockerfile")
    assert image.tag.startswith(f"{image.release}-")


@pytest.mark.parametrize(
    ("path", "image"),
    [("deploy/rabbitmq/Dockerfile", "rabbitmq"), ("deploy/postgres/Dockerfile", "postgres")],
)
def test_a_dockerfile_with_one_external_base_needs_no_stage(path: str, image: str) -> None:
    assert pinned_image(ROOT / path, image).name == image


def test_a_correctly_digested_image_of_another_family_is_refused() -> None:
    with pytest.raises(UnpinnedImageError, match="names python, expected node"):
        pinned_image(ROOT / "Dockerfile", "node", "base")


def test_scratch_and_earlier_stages_are_internal(tmp_path: Path) -> None:
    path = dockerfile(
        tmp_path,
        f"FROM python:3.15.2-slim@{DIGEST} AS base\n"
        "FROM base AS build\n"
        "from scratch as files\n"
        "FROM Build AS runtime\n",
    )

    assert pinned_image(path, "python") == PinnedImage("python", "3.15.2-slim", DIGEST)


def test_a_platform_flag_before_the_image_is_read(tmp_path: Path) -> None:
    path = dockerfile(tmp_path, f"FROM --platform=linux/amd64 node:26.1.0@{DIGEST} AS base\n")

    assert pinned_image(path, "node", "BASE").reference == f"node:26.1.0@{DIGEST}"


@pytest.mark.parametrize(
    ("text", "stage", "message"),
    [
        ("FROM python:3.15.2-slim AS base\n", "base", "not pinned by digest"),
        (f"FROM python@{DIGEST} AS base\n", "base", "not pinned by digest"),
        (f"FROM python:3.15.2@{DIGEST} AS base\n", "runtime", "has no stage runtime"),
        (
            f"FROM python:3.15.2@{DIGEST} AS base\nFROM base AS build\n",
            "build",
            "Stage build of .* is not built from an external image",
        ),
        (
            "FROM scratch AS files\n",
            "files",
            "Stage files of .* is not built from an external image",
        ),
        (f"FROM python:3.15.2@{DIGEST} AS a\nFROM python:3.15.3@{DIGEST} AS b\n", None, "has 2"),
        ("FROM scratch\n", None, "has 0 external FROM lines"),
        (
            f"FROM python:3.15.2@{DIGEST} AS base\nFROM python:3.15.3@{DIGEST} AS BASE\n",
            "base",
            "names stage base twice",
        ),
        (
            f"FROM python:3.15.2@{DIGEST} AS base\nFROM python:3.15.3@{DIGEST} AS BASE\n",
            None,
            "names stage base twice",
        ),
        (
            f"FROM python:3.15.1@{DIGEST} AS build\nRUN <<EOF\n"
            f"FROM python:3.15.1@{DIGEST} AS base\nEOF\nFROM python:3.15.2@{DIGEST} AS base\n",
            "base",
            "names stage base twice",
        ),
        (f"FROM python:3.15.2-\u015f@{DIGEST} AS base\n", "base", "not pinned by digest"),
        (
            f"FROM python:3.15.2@{DIGEST}\nRUN <<EOF\nFROM python:3.15.1@{DIGEST}\nEOF\n",
            None,
            "has 2",
        ),
        (f"FROM \\\n    python:3.15.2@{DIGEST} AS base\n", None, "not pinned by digest"),
    ],
)
def test_an_unreadable_pin_is_refused(
    tmp_path: Path, text: str, stage: str | None, message: str
) -> None:
    with pytest.raises(UnpinnedImageError, match=message):
        pinned_image(dockerfile(tmp_path, text), "python", stage)


@pytest.mark.parametrize(
    ("options", "printed"),
    [([], f"rabbitmq:4.4.1@{DIGEST}"), (["--release"], "4.4.1")],
)
def test_the_command_prints_the_reference_or_its_release(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], options: list[str], printed: str
) -> None:
    path = dockerfile(tmp_path, f"FROM rabbitmq:4.4.1@{DIGEST}\n")

    assert main([str(path), "rabbitmq", *options]) == 0
    assert capsys.readouterr().out == f"{printed}\n"


@pytest.mark.parametrize("text", [None, "FROM rabbitmq:4.4.1\n"])
def test_the_command_exits_2_without_printing_a_reference(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], text: str | None
) -> None:
    path = tmp_path / "Dockerfile" if text is None else dockerfile(tmp_path, text)

    with pytest.raises(SystemExit) as exit_info:
        main([str(path), "rabbitmq"])

    assert exit_info.value.code == 2
    assert capsys.readouterr().out == ""


def test_the_script_reads_a_stage_from_any_working_directory(tmp_path: Path) -> None:
    result = subprocess.run(  # noqa: S603 -- The running interpreter on a tracked script.
        [
            sys.executable,
            str(ROOT / "deploy" / "pinned_image.py"),
            str(ROOT / "web" / "Dockerfile"),
            "node",
            "--stage",
            "base",
            "--release",
        ],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )

    assert result.stdout == f"{pinned_image(ROOT / 'web' / 'Dockerfile', 'node', 'base').release}\n"
