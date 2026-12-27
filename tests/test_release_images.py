import json
import re
import subprocess
import sys
import threading
from pathlib import Path

import pytest
import yaml

from deploy import ci_images, pin_release_images, release_state

ROOT = Path(__file__).resolve().parents[1]
REPOSITORY = "us-central1-docker.pkg.dev/pyracast/pyracast"
PACKAGES = {
    "BACKEND_IMAGE": "backend",
    "WEB_IMAGE": "web",
    "GATEWAY_IMAGE": "gateway",
    "POSTGRES_IMAGE": "postgres",
    "RABBITMQ_IMAGE": "rabbitmq",
}
IMAGES = {key: f"{REPOSITORY}/{package}@sha256:{'1' * 64}" for key, package in PACKAGES.items()}
# The base of the broker every live release has built since 8 December.
LIVE_RELEASE_BROKER = (
    "rabbitmq:4.4.1@sha256:081a2fa04e33290157429b45fd6ec58ac4ed4007d7851fdc33d9d18f626699d7"
)
RELEASE_PLATFORM = "linux/amd64"
PUBLIC_BROKER = (
    "rabbitmq:4.4.1@sha256:183272aa2ff82718cabeef343de8d9a900931ea65fda4e563fed2a6d9efde578"
)


def test_a_release_names_five_images_each_published_as_its_own_package() -> None:
    assert pin_release_images.IMAGE_PACKAGES == PACKAGES
    assert tuple(PACKAGES) == release_state.IMAGE_KEYS
    assert tuple(PACKAGES.values()) == ci_images.IMAGES


def test_every_compose_service_runs_an_image_the_release_names() -> None:
    compose = yaml.safe_load((ROOT / "deploy/compose.yaml").read_text(encoding="utf-8"))
    named: set[str] = set()
    for service, settings in compose["services"].items():
        match = re.fullmatch(
            r"\$\{([A-Z]+_IMAGE):\?Set \1 to the verified digest\}", settings["image"]
        )
        assert match, service
        named.add(match[1])

    assert named == set(PACKAGES)


@pytest.mark.parametrize(
    ("script", "before", "after"),
    [
        ("scan-images.sh", "", ""),
        ("smoke.sh", "", " service|reset|restore"),
        ("install-release.sh", "SHA ", " BUNDLE MIGRATION_JSON"),
    ],
)
def test_each_script_given_the_release_images_takes_every_one_in_release_order(
    script: str, before: str, after: str
) -> None:
    source = (ROOT / "deploy" / script).read_text(encoding="utf-8")
    count = len(before.split()) + len(PACKAGES) + len(after.split())

    assert f"{script} {before}{' '.join(PACKAGES)}{after}'" in source
    assert f"[[ $# == {count}" in source
    if not before:
        exported = " ".join(f"{key}=${index}" for index, key in enumerate(PACKAGES, start=1))
        assert f"export {exported}" in source


def test_ci_runs_every_part_of_the_smoke_in_a_check_of_its_own() -> None:
    script = (ROOT / "deploy/smoke.sh").read_text(encoding="utf-8")
    accepted = re.search(r"\$6 =~ \^\(([a-z|]+)\)\$", script)
    assert accepted
    parts = accepted[1].split("|")
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    job = workflow["jobs"]["image_checks"]
    run = {
        step["if"]: step["run"].split()[-1]
        for step in job["steps"]
        if step.get("run", "").startswith("bash deploy/smoke.sh ")
    }

    assert run == {f"matrix.check == 'smoke-{part}'": part for part in parts}
    assert {f"smoke-{part}" for part in parts} <= set(job["strategy"]["matrix"]["check"])


def test_every_release_image_is_built_for_the_one_release_platform() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    platforms = {
        step["with"]["platforms"]
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
        if "platforms" in step.get("with", {})
    }

    assert platforms == {RELEASE_PLATFORM}


def test_the_built_broker_starts_on_the_data_of_the_live_releases_broker_and_back() -> None:
    script = (ROOT / "deploy" / "test-broker-rollback.sh").read_text(encoding="utf-8")
    started = [line for line in script.splitlines() if line.startswith("start_broker ")]

    assert f"\nprevious_base={LIVE_RELEASE_BROKER}\n" in script
    assert "\nprevious=pyracast-rabbitmq:previous\n" in script
    built_previous = script.index(
        f'docker buildx build --platform {RELEASE_PLATFORM} --load --tag "$previous" "$context"\n'
    )
    assert script.index('cp -R "$root/deploy/rabbitmq" "$context"\n') < built_previous
    assert script.index('grep -qxF "FROM $previous_base" "$context/Dockerfile"\n') < built_previous
    assert built_previous < script.index('start_broker "$previous"')
    assert "docker pull" not in script
    assert started == [
        'start_broker "$previous"',
        'start_broker "$built"',
        'start_broker "$previous"',
    ]


@pytest.mark.parametrize(
    "values",
    [
        [],
        {"BACKEND_IMAGE": IMAGES["BACKEND_IMAGE"]},
        {**IMAGES, "SECRET_KEY": "must-not-be-read"},
        {**IMAGES, "POSTGRES_IMAGE": IMAGES["POSTGRES_IMAGE"].replace("pyracast/", "other/")},
        {**IMAGES, "POSTGRES_IMAGE": f"{REPOSITORY}/postgres:latest"},
        {**IMAGES, "POSTGRES_IMAGE": IMAGES["BACKEND_IMAGE"]},
        {**IMAGES, "RABBITMQ_IMAGE": PUBLIC_BROKER},
        {key: value for key, value in IMAGES.items() if key != "POSTGRES_IMAGE"},
        {key: value for key, value in IMAGES.items() if key != "RABBITMQ_IMAGE"},
    ],
)
def test_release_images_reject_unexpected_or_mutable_identities(values: object) -> None:
    with pytest.raises(ValueError, match="release image"):
        pin_release_images.validate_images(json.dumps(values), REPOSITORY)


def test_current_release_reads_only_image_values_without_executing_environment(
    tmp_path: Path,
) -> None:
    current = tmp_path / "current"
    deploy = current / "deploy"
    deploy.mkdir(parents=True)
    source = "\n".join(f"{key}={value}" for key, value in IMAGES.items())
    (deploy / "release.env").write_text(source + "\nIGNORED=$(exit 99)\n")
    script = pin_release_images.CURRENT_IMAGES_SCRIPT.replace(
        "Path('/opt/pyracast/current')",
        f"Path({str(current)!r})",
    )
    result = subprocess.check_output([sys.executable, "-c", script], text=True)  # noqa: S603
    assert pin_release_images.parse_current_images(result, REPOSITORY) == IMAGES


@pytest.mark.parametrize(
    "content",
    [
        "SITE_ADDRESS=example.com\n",
        "".join(f"{key}={value}\n" for key, value in IMAGES.items() if key != "POSTGRES_IMAGE"),
        "".join(f"{key}={value}\n" for key, value in IMAGES.items() if key != "RABBITMQ_IMAGE"),
    ],
)
def test_missing_current_release_is_distinct_from_a_broken_existing_release(
    tmp_path: Path, content: str
) -> None:
    current = tmp_path / "current"
    script = pin_release_images.CURRENT_IMAGES_SCRIPT.replace(
        "Path('/opt/pyracast/current')",
        f"Path({str(current)!r})",
    )
    result = subprocess.check_output([sys.executable, "-c", script], text=True)  # noqa: S603
    assert pin_release_images.parse_current_images(result, REPOSITORY) == {}
    current.mkdir()
    with pytest.raises(subprocess.CalledProcessError):
        subprocess.check_output([sys.executable, "-c", script], stderr=subprocess.DEVNULL)  # noqa: S603
    (current / "deploy").mkdir()
    (current / "deploy/release.env").write_text(content)
    with pytest.raises(subprocess.CalledProcessError):
        subprocess.check_output([sys.executable, "-c", script], stderr=subprocess.DEVNULL)  # noqa: S603


def test_current_release_access_errors_abort_retention_pinning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def denied(command: list[str], **_kwargs: object) -> str:
        raise subprocess.CalledProcessError(255, command)

    monkeypatch.setattr(subprocess, "check_output", denied)
    with pytest.raises(subprocess.CalledProcessError):
        pin_release_images.current_images("pyracast", "us-central1-a", "pyracast", REPOSITORY)


@pytest.mark.parametrize("images", [IMAGES, {}])
def test_current_release_ignores_ssh_bootstrap_output_around_its_framed_record(
    monkeypatch: pytest.MonkeyPatch,
    images: dict[str, str],
) -> None:
    output = (
        "Generating public/private rsa key pair.\n"
        "Your identification has been saved in temporary-key.\n"
        "unrelated {banner} output\n"
        "PYRACAST_RELEASE_IMAGES=" + json.dumps(images) + "\r\n"
        "Connection closed.\n"
    )
    monkeypatch.setattr(subprocess, "check_output", lambda *_args, **_kwargs: output)
    assert (
        pin_release_images.current_images("pyracast", "us-central1-a", "pyracast", REPOSITORY)
        == images
    )


@pytest.mark.parametrize(
    "output",
    [
        "{}\n",
        "SSH banner only\n",
        " PYRACAST_RELEASE_IMAGES={}\n",
        "PYRACAST_RELEASE_IMAGES={}\nPYRACAST_RELEASE_IMAGES={}\n",
        "PYRACAST_RELEASE_IMAGES=not-json\n",
        'PYRACAST_RELEASE_IMAGES={"BACKEND_IMAGE":"mutable:latest"}\n',
    ],
)
def test_current_release_protocol_rejects_missing_ambiguous_or_invalid_records(output: str) -> None:
    with pytest.raises(
        ValueError, match=r"current release image record|Expecting value|release image"
    ):
        pin_release_images.parse_current_images(output, REPOSITORY)


@pytest.mark.parametrize("stale", [None, "postgres"])
def test_production_retention_pins_every_image_side_by_side_and_requires_its_digest(
    monkeypatch: pytest.MonkeyPatch, stale: str | None
) -> None:
    commands: list[list[str]] = []
    together = threading.Barrier(len(IMAGES), timeout=30)

    def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        together.wait()
        commands.append(command)
        return subprocess.CompletedProcess(command, 0)

    def inspect(command: list[str], **_kwargs: object) -> str:
        assert command[:4] == ["docker", "buildx", "imagetools", "inspect"]
        return "sha256:" + ("2" if f"/{stale}:" in command[4] else "1") * 64

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "check_output", inspect)
    if stale is None:
        pin_release_images.pin_images(IMAGES, "pyracast")
    else:
        with pytest.raises(ValueError, match=f"retention tag does not match .*/{stale}"):
            pin_release_images.pin_images(IMAGES, "pyracast")

    assert sorted(commands) == sorted(
        [
            "gcloud",
            "artifacts",
            "docker",
            "tags",
            "add",
            image,
            f"{image.partition('@')[0]}:production",
            "--project=pyracast",
            "--quiet",
        ]
        for image in IMAGES.values()
    )


def test_a_failed_retention_tag_fails_the_release_and_names_no_image(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if "/web@" in command[5]:
            raise subprocess.CalledProcessError(1, command)
        return subprocess.CompletedProcess(command, 0)

    workflow_environment(monkeypatch, {})
    monkeypatch.setattr(pin_release_images, "current_images", lambda *_arguments: IMAGES)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "check_output", lambda *_a, **_k: "sha256:" + "1" * 64)

    with pytest.raises(subprocess.CalledProcessError):
        pin_release_images.main([])

    assert capsys.readouterr().out == ""


def workflow_environment(monkeypatch: pytest.MonkeyPatch, images: dict[str, str]) -> None:
    environment = {
        "GCP_PROJECT_ID": "pyracast",
        "GCP_ARTIFACT_REPOSITORY": REPOSITORY,
        "GCP_ZONE": "us-central1-a",
        "GCP_INSTANCE": "pyracast-vm",
        **images,
    }
    for key in PACKAGES:
        monkeypatch.delenv(key, raising=False)
    for key, value in environment.items():
        monkeypatch.setenv(key, value)


def test_main_tags_and_names_the_images_the_host_runs_not_those_just_published(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pinned: list[tuple[dict[str, str], str]] = []
    running = IMAGES | {"POSTGRES_IMAGE": f"{REPOSITORY}/postgres@sha256:{'2' * 64}"}

    def current(*arguments: str) -> dict[str, str]:
        assert arguments == ("pyracast", "us-central1-a", "pyracast-vm", REPOSITORY)
        return running

    workflow_environment(monkeypatch, IMAGES)
    monkeypatch.setattr(pin_release_images, "current_images", current)
    monkeypatch.setattr(
        pin_release_images, "pin_images", lambda images, project: pinned.append((images, project))
    )

    pin_release_images.main([])

    assert pinned == [(running, "pyracast")]
    assert capsys.readouterr().out.split() == list(running.values())
