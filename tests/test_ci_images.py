import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import cast

import pytest

from deploy import ci_images

SHA = "1" * 40
INDEX = "application/vnd.oci.image.index.v1+json"
MANIFEST = "application/vnd.oci.image.manifest.v1+json"


def test_the_archives_are_loaded_and_published_for_every_release_image() -> None:
    script = (Path(__file__).resolve().parents[1] / "deploy" / "oci-images.sh").read_text(
        encoding="utf-8"
    )
    loops = re.findall(r"^ +for image in ([a-z ]+); do$", script, flags=re.MULTILINE)

    assert ci_images.IMAGES == ("backend", "web", "gateway", "postgres", "rabbitmq")
    assert loops == [" ".join(ci_images.IMAGES)] * 2


@pytest.mark.parametrize(
    ("present", "failures", "pulls", "waits"),
    [
        (True, 9, 0, []),
        (False, 0, 1, []),
        (False, 2, 3, ["4", "8"]),
        (False, 5, 5, ["4", "8", "16", "32"]),
    ],
)
def test_the_pinned_image_tool_is_pulled_before_its_first_use_and_retried(
    tmp_path: Path, present: bool, failures: int, pulls: int, waits: list[str]
) -> None:
    log = tmp_path / "calls"
    fakes = {
        "docker": """
printf '%s %s\\n' "$1" "${!#}" >> "$LOG_FILE"
case "$1" in
  image) exit "$ABSENT" ;;
  pull)
    if (( $(grep -c '^pull ' "$LOG_FILE") <= FAILURES )); then
      echo 'TLS handshake timeout' >&2
      exit 1
    fi
    ;;
  run) exit 3 ;;
esac
""",
        "sleep": """printf 'sleep %s\\n' "$1" >> "$LOG_FILE"\n""",
    }
    for name, body in fakes.items():
        (tmp_path / name).write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
        (tmp_path / name).chmod(0o755)
    bash = shutil.which("bash")
    assert bash is not None

    outcome = subprocess.run(  # noqa: S603
        [bash, "deploy/oci-images.sh", "load", str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
        env={
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "LOG_FILE": str(log),
            "ABSENT": str(int(not present)),
            "FAILURES": str(failures),
        },
    )

    calls = [line.split(" ", 1) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [value for verb, value in calls if verb == "sleep"] == waits
    assert sum(verb == "pull" for verb, _ in calls) == pulls
    obtained = present or failures < 5
    assert [verb for verb, _ in calls].count("run") == len(ci_images.IMAGES) * int(obtained)
    assert outcome.returncode == (3 if obtained else 1)
    assert ("TLS handshake timeout" in outcome.stderr) == (pulls > 0 and failures > 0)


FAKE_REGISTRY = """
import hashlib
import os
import sys
import time
from pathlib import Path

state = Path(os.environ["FAKE_STATE"])
arguments = sys.argv[1:]


def manifest(image):
    return f"manifest of {image}".encode()


if arguments[0] != "run" or "login" in arguments:
    raise SystemExit(0)
if "inspect" in arguments:
    image = arguments[-1].rsplit("/", 1)[1].split("@")[0]
    if not (state / f"holds-{image}").exists():
        print("manifest unknown", file=sys.stderr)
        raise SystemExit(1)
    sys.stdout.buffer.write(manifest(image))
    raise SystemExit(0)
image = arguments[-1].rsplit("/", 1)[1].split(":")[0]
(state / f"started-{image}").touch()
# Every copy waits for the others, so copies made one after another fail here.
expected = os.environ["COPIES"].split()
deadline = time.monotonic() + 30
while not all((state / f"started-{other}").exists() for other in expected):
    if time.monotonic() > deadline:
        raise SystemExit(9)
    time.sleep(0.01)
if image == os.environ["FAILING"]:
    raise SystemExit(1)
(state / f"holds-{image}").touch()
volume = next(a for a in arguments if a.endswith(":/credentials"))
credentials = Path(volume.removesuffix(":/credentials"))
digest = "sha256:" + hashlib.sha256(manifest(image)).hexdigest()
(credentials / f"{image}.digest").write_text(digest)
"""
REGISTRY = "us-central1-docker.pkg.dev/project/repository"


@pytest.mark.parametrize(
    ("held", "failing"),
    [((), ""), (("gateway", "postgres", "rabbitmq"), ""), ((), "web"), (("backend",), "gateway")],
)
def test_images_are_copied_side_by_side_and_named_only_when_every_one_is_in_the_registry(
    tmp_path: Path, held: tuple[str, ...], failing: str
) -> None:
    fakes, state, directory = (tmp_path / name for name in ("bin", "state", "images"))
    for created in (fakes, state, directory):
        created.mkdir()
    docker = fakes / "docker"
    docker.write_text(f"#!{sys.executable}\n{FAKE_REGISTRY}", encoding="utf-8")
    docker.chmod(0o755)
    digests = {
        image: "sha256:" + hashlib.sha256(f"manifest of {image}".encode()).hexdigest()
        for image in ci_images.IMAGES
    }
    (directory / "images.json").write_text(
        json.dumps({"images": {image: {"digest": digests[image]} for image in digests}}),
        encoding="utf-8",
    )
    for image in held:
        (state / f"holds-{image}").touch()
    copies = [image for image in ci_images.IMAGES if image not in held]
    bash = shutil.which("bash")
    assert bash is not None

    outcome = subprocess.run(  # noqa: S603 -- Resolved bash on the tracked publish script.
        [bash, "deploy/oci-images.sh", "publish", str(directory), SHA, REGISTRY],
        check=False,
        capture_output=True,
        text=True,
        env={
            "PATH": f"{fakes}{os.pathsep}{os.environ['PATH']}",
            "TMPDIR": str(tmp_path),
            "GITHUB_ENV": str(tmp_path / "environment"),
            "REGISTRY_ACCESS_TOKEN": "token",
            "FAKE_STATE": str(state),
            "COPIES": " ".join(copies),
            "FAILING": failing,
        },
    )

    assert sorted(path.name for path in state.glob("started-*")) == sorted(
        f"started-{image}" for image in copies
    )
    assert outcome.returncode == (1 if failing else 0), outcome.stderr
    named = tmp_path / "environment"
    if failing:
        assert not named.exists()
    else:
        assert sorted(named.read_text(encoding="utf-8").splitlines()) == sorted(
            f"{image.upper()}_IMAGE={REGISTRY}/{image}@{digests[image]}" for image in digests
        )


FAKE_COPY = """
import os
import sys
from pathlib import Path

arguments = sys.argv[1:]
if arguments[0] == "run" and "copy" in arguments:
    volume = next(a for a in arguments if a.endswith(":/kept"))
    target = arguments[-1].removeprefix("oci-archive:/kept/")
    Path(volume.removesuffix(":/kept"), target).write_text(arguments[-2])
    raise SystemExit(int(os.environ["COPY_STATUS"]))
"""


@pytest.mark.parametrize("problem", ["", "copy fails", "image unnamed"])
def test_a_release_leaves_the_support_images_that_run_under_the_tree_of_their_folder(
    tmp_path: Path, problem: str
) -> None:
    fakes, directory = tmp_path / "bin", tmp_path / "images"
    fakes.mkdir()
    directory.mkdir()
    docker = fakes / "docker"
    docker.write_text(f"#!{sys.executable}\n{FAKE_COPY}", encoding="utf-8")
    docker.chmod(0o755)
    built, serving = ("sha256:" + digit * 64 for digit in "12")
    (directory / "images.json").write_text(
        json.dumps({"images": {image: {"digest": built} for image in ci_images.IMAGES}}),
        encoding="utf-8",
    )
    for image in ci_images.IMAGES:
        (directory / f"{image}.oci.tar").write_text(f"built {image}", encoding="utf-8")
    running = dict.fromkeys(ci_images.IMAGES, built) | {"postgres": serving}
    if problem == "image unnamed":
        del running["rabbitmq"]
    bash, git = shutil.which("bash"), shutil.which("git")
    assert bash is not None
    assert git is not None
    commit, *trees = subprocess.run(  # noqa: S603 -- Resolved git with fixed arguments.
        [git, "rev-parse", "HEAD", *(f"HEAD:deploy/{name}" for name in ci_images.SUPPORT_IMAGES)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()

    outcome = subprocess.run(  # noqa: S603 -- Resolved bash on the tracked script.
        [bash, "deploy/oci-images.sh", "keep", str(directory), commit, REGISTRY],
        check=False,
        capture_output=True,
        text=True,
        input="\n\n".join(f"{REGISTRY}/{image}@{digest}" for image, digest in running.items()),
        env={
            "PATH": f"{fakes}{os.pathsep}{os.environ['PATH']}",
            "TMPDIR": str(tmp_path),
            "GITHUB_OUTPUT": str(tmp_path / "outputs"),
            "REGISTRY_ACCESS_TOKEN": "token",
            "COPY_STATUS": str(int(problem == "copy fails")),
        },
    )

    assert (outcome.returncode == 0) is (problem == ""), outcome.stderr
    if problem:
        return
    kept = {
        path.relative_to(directory / "kept").as_posix(): path.read_text(encoding="utf-8")
        for path in (directory / "kept").glob("*/*")
    }
    assert kept == {
        "gateway/gateway.oci.tar": "built gateway",
        "gateway/gateway.digest": f"{built}\n",
        "postgres/postgres.oci.tar": f"docker://{REGISTRY}/postgres@{serving}",
        "postgres/postgres.digest": f"{serving}\n",
        "rabbitmq/rabbitmq.oci.tar": "built rabbitmq",
        "rabbitmq/rabbitmq.digest": f"{built}\n",
    }
    assert (tmp_path / "outputs").read_text(encoding="utf-8").splitlines() == [
        f"{image}=support-image-{image}-{tree}"
        for image, tree in zip(ci_images.SUPPORT_IMAGES, trees, strict=True)
    ]


def test_json_object_rejects_non_string_keys() -> None:
    with pytest.raises(ValueError, match="JSON object keys must be strings"):
        ci_images._object({"name": "image", 1: "invalid"})


def _archive(
    directory: Path, *, revision: str = SHA, defect: str = "", modern: bool = True
) -> tuple[Path, str, str]:
    entries: dict[str, bytes] = {}

    def blob(value: object, media_type: str) -> dict[str, object]:
        content = json.dumps(value, sort_keys=True).encode()
        digest = "sha256:" + hashlib.sha256(content).hexdigest()
        entries["blobs/sha256/" + digest[7:]] = content
        return {"mediaType": media_type, "digest": digest, "size": len(content)}

    config = blob(
        {
            "architecture": "amd64",
            "os": "windows" if defect == "platform" else "linux",
            "config": {
                "Labels": {"org.opencontainers.image.revision": revision},
            },
        },
        "application/vnd.oci.image.config.v1+json",
    )
    runtime = blob(
        {
            "schemaVersion": 1 if defect == "manifest-schema" else 2,
            "mediaType": MANIFEST,
            "config": config,
            "layers": [],
        },
        MANIFEST,
    )
    runtime_digest = str(runtime["digest"])
    layers = []
    provenance = "https://slsa.dev/provenance/v1" if modern else "https://slsa.dev/provenance/v0.2"
    for predicate in ("https://spdx.dev/Document", provenance):
        if defect == "missing-sbom" and predicate == "https://spdx.dev/Document":
            continue
        subject = "0" * 64 if defect == "wrong-subject" else runtime_digest[7:]
        layers.append(
            blob(
                {
                    "_type": "https://in-toto.io/Statement/v1",
                    "subject": [
                        {"name": "image", "digest": {"sha256": subject}},
                    ],
                    "predicateType": predicate,
                    "predicate": {},
                },
                "application/json" if defect == "layer-type" else "application/vnd.in-toto+json",
            )
        )
    if defect == "untyped-predicate":
        layers.append(
            blob(
                {"subject": [{"digest": {"sha256": runtime_digest[7:]}}], "predicateType": 7},
                "application/vnd.in-toto+json",
            )
        )
    attestation: dict[str, object] = {
        "schemaVersion": 2,
        "mediaType": MANIFEST,
        "config": blob({}, "application/vnd.oci.empty.v1+json"),
        "layers": layers,
    }
    if modern:
        attestation.update(
            {
                "artifactType": "application/vnd.docker.attestation.manifest.v1+json",
                "subject": {**runtime, "size": 1} if defect == "subject" else runtime.copy(),
            }
        )
    attestation_descriptor = blob(attestation, MANIFEST)
    attestation_descriptor.update(
        {
            "platform": {"architecture": "unknown", "os": "unknown"},
            "annotations": {
                "vnd.docker.reference.type": "attestation-manifest",
                "vnd.docker.reference.digest": (
                    "sha256:" + "0" * 64 if defect == "unbound" else runtime_digest
                ),
            },
        }
    )
    runtime["platform"] = {"architecture": "amd64", "os": "linux"}
    if defect == "manifest-type":
        runtime["mediaType"] = "application/vnd.docker.distribution.manifest.v2+json"
    if defect == "size":
        runtime["size"] = int(str(runtime["size"])) + 1
    if defect == "urls":
        runtime["urls"] = ["https://registry.example/blob"]
    manifests = [runtime, attestation_descriptor]
    if defect == "duplicate-platform":
        manifests.append(runtime)
    root = blob(
        {
            "schemaVersion": 1 if defect == "index-schema" else 2,
            "mediaType": INDEX,
            "manifests": manifests,
        },
        INDEX,
    )
    roots = [root, root] if defect == "two-roots" else [root]
    entries["index.json"] = json.dumps({"schemaVersion": 2, "manifests": roots}).encode()
    if defect != "missing-layout":
        version = "2.0.0" if defect == "layout-version" else "1.0.0"
        entries["oci-layout"] = json.dumps({"imageLayoutVersion": version}).encode()
    if defect == "corrupt-blob":
        entries["blobs/sha256/" + str(config["digest"])[7:]] = b"{}"
    if defect == "missing-blob":
        del entries["blobs/sha256/" + str(config["digest"])[7:]]
    path = directory / "backend.oci.tar"
    with tarfile.open(path, "w") as archive:
        for name in ("blobs", "blobs/sha256"):
            member = tarfile.TarInfo(name)
            member.type = tarfile.DIRTYPE
            archive.addfile(member)
        for name, content in entries.items():
            member = tarfile.TarInfo(name)
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
        if defect in {"symlink", "traversal", "duplicate"}:
            member = tarfile.TarInfo(
                {"symlink": "linked", "traversal": "../escape", "duplicate": "index.json"}[defect]
            )
            if defect == "symlink":
                member.type = tarfile.SYMTYPE
                member.linkname = "index.json"
            archive.addfile(member)
    return path, str(root["digest"]), str(config["digest"])


@pytest.mark.parametrize("modern", [True, False])
def test_oci_archive_records_exact_attested_build(tmp_path: Path, modern: bool) -> None:
    path, digest, config_digest = _archive(tmp_path, modern=modern)
    assert ci_images.inspect_archive(path, SHA, digest) == {
        "digest": digest,
        "config_digest": config_digest,
        "archive_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }


@pytest.mark.parametrize(
    ("defect", "message"),
    [
        ("missing-sbom", "Missing provenance or SBOM"),
        ("wrong-subject", "In-toto subject"),
        ("unbound", "Unbound OCI"),
        ("duplicate-platform", "one linux/amd64"),
        ("corrupt-blob", "blob digest mismatch"),
        ("missing-blob", "Missing OCI blob"),
        ("symlink", "Unsafe OCI"),
        ("traversal", "Unsafe OCI"),
        ("duplicate", "Duplicate OCI"),
        ("missing-layout", "Missing OCI layout"),
        ("layout-version", "Invalid OCI layout version"),
        ("two-roots", "Expected one OCI image index"),
        ("index-schema", "Invalid OCI image index"),
        ("manifest-type", "Expected an OCI image manifest"),
        ("manifest-schema", "Invalid OCI manifest"),
        ("size", "OCI blob size mismatch"),
        ("urls", "External OCI blobs are not permitted"),
        ("platform", "Runtime configuration platform mismatch"),
        ("subject", "OCI attestation subject mismatch"),
        ("layer-type", "Expected an in-toto attestation"),
    ],
)
def test_oci_archive_rejects_tampering(tmp_path: Path, defect: str, message: str) -> None:
    path, digest, _ = _archive(tmp_path, defect=defect)
    with pytest.raises(ValueError, match=message):
        ci_images.inspect_archive(path, SHA, digest)


def test_oci_archive_rejects_another_revision_and_build_output(tmp_path: Path) -> None:
    path, digest, _ = _archive(tmp_path, revision="2" * 40)
    with pytest.raises(ValueError, match="Runtime revision mismatch"):
        ci_images.inspect_archive(path, SHA, digest)
    with pytest.raises(ValueError, match="Build output digest mismatch"):
        ci_images.inspect_archive(path, SHA, "sha256:" + "0" * 64)


@pytest.mark.parametrize("mutation", ["tree", "run_id", "run_attempt", "archive", "digest"])
def test_cli_rechecks_trusted_identity_and_archive_bytes(tmp_path: Path, mutation: str) -> None:
    path, digest, _ = _archive(tmp_path)
    content = path.read_bytes()
    for name in ci_images.IMAGES:
        (tmp_path / f"{name}.oci.tar").write_bytes(content)
        (tmp_path / f"{name}.digest").write_text(digest + "\n")
    command = [sys.executable, "deploy/ci_images.py", "prepare", str(tmp_path), SHA, "42", "3"]
    subprocess.run(command, check=True)  # noqa: S603
    command[2] = "verify"
    subprocess.run(command, check=True)  # noqa: S603
    if mutation == "archive":
        with path.open("ab") as stream:
            stream.write(b"tampered")
    elif mutation == "digest":
        (tmp_path / "backend.digest").write_text("sha256:" + "0" * 64)
    else:
        manifest = tmp_path / "images.json"
        values = json.loads(manifest.read_text())
        values[mutation] = "2" * 40 if mutation == "tree" else 99
        manifest.write_text(json.dumps(values))
    result = subprocess.run(command, check=False, capture_output=True, text=True)  # noqa: S603
    assert result.returncode != 0
    assert "mismatch" in result.stderr


def test_oci_archive_ignores_an_attestation_layer_without_a_predicate_type(tmp_path: Path) -> None:
    path, digest, _ = _archive(tmp_path, defect="untyped-predicate")

    assert ci_images.inspect_archive(path, SHA, digest)["digest"] == digest


@pytest.mark.parametrize(
    ("check", "value", "message"),
    [
        (ci_images._object, [], "Expected a JSON object"),
        (ci_images._objects, {}, "Expected a JSON array"),
        (ci_images._digest, "sha256:" + "0" * 63, "Invalid OCI digest"),
        (ci_images._digest, None, "Invalid OCI digest"),
    ],
)
def test_oci_documents_reject_values_of_the_wrong_shape(
    check: Callable[[object], object], value: object, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        check(value)


class Archive:
    def __init__(self, member: tarfile.TarInfo) -> None:
        self.member = member

    def __iter__(self) -> Iterator[tarfile.TarInfo]:
        return iter([self.member])

    def getmember(self, _name: str) -> tarfile.TarInfo:
        return self.member

    def extractfile(self, _member: tarfile.TarInfo) -> None:
        return None


def test_oci_documents_are_read_only_from_bounded_regular_files() -> None:
    oversized = tarfile.TarInfo("index.json")
    oversized.size = 128 * 1024 * 1024 + 1
    blob = tarfile.TarInfo("blobs/sha256/" + "0" * 64)

    with pytest.raises(ValueError, match="Oversized OCI JSON document"):
        ci_images._json(cast(tarfile.TarFile, Archive(oversized)), "index.json")
    with pytest.raises(ValueError, match="Missing OCI document"):
        ci_images._json(cast(tarfile.TarFile, Archive(tarfile.TarInfo("index.json"))), "index.json")
    with pytest.raises(ValueError, match="Missing OCI blob data"):
        ci_images._check_entries(cast(tarfile.TarFile, Archive(blob)))


def test_the_ci_image_record_needs_a_full_tree_and_positive_run_identity(tmp_path: Path) -> None:
    for tree, run_id, run_attempt in [("1" * 39, 1, 1), (SHA, 0, 1), (SHA, 1, 0)]:
        with pytest.raises(ValueError, match="Invalid CI identity"):
            ci_images.record(tmp_path, tree, run_id, run_attempt)


@pytest.mark.parametrize("name", ci_images.IMAGES)
def test_only_a_support_image_may_come_from_an_earlier_tree(tmp_path: Path, name: str) -> None:
    source = tmp_path / "source"
    source.mkdir()
    for image in ci_images.IMAGES:
        path, digest, _ = _archive(source, revision="2" * 40 if image == name else SHA)
        (tmp_path / f"{image}.oci.tar").write_bytes(path.read_bytes())
        (tmp_path / f"{image}.digest").write_text(digest + "\n")

    if name in ci_images.SUPPORT_IMAGES:
        assert ci_images.record(tmp_path, SHA, 42, 3)["tree"] == SHA
    else:
        with pytest.raises(ValueError, match="Runtime revision mismatch"):
            ci_images.record(tmp_path, SHA, 42, 3)


def test_verify_accepts_only_the_record_that_prepare_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, digest, _ = _archive(tmp_path)
    for name in ci_images.IMAGES:
        (tmp_path / f"{name}.oci.tar").write_bytes(path.read_bytes())
        (tmp_path / f"{name}.digest").write_text(digest + "\n")

    def command(step: str) -> None:
        monkeypatch.setattr(sys, "argv", ["ci_images.py", step, str(tmp_path), SHA, "42", "3"])
        ci_images.main()

    command("prepare")
    command("verify")
    manifest = tmp_path / "images.json"
    record = json.loads(manifest.read_text(encoding="utf-8"))
    assert (record["tree"], record["run_id"], record["run_attempt"]) == (SHA, 42, 3)
    manifest.write_text(json.dumps({**record, "run_attempt": 4}), encoding="utf-8")
    with pytest.raises(ValueError, match="CI image record mismatch"):
        command("verify")


def test_record_inspects_every_release_image_concurrently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, digest, config_digest = _archive(tmp_path)
    content = path.read_bytes()
    for name in ci_images.IMAGES:
        (tmp_path / f"{name}.oci.tar").write_bytes(content)
        (tmp_path / f"{name}.digest").write_text(digest + "\n", encoding="utf-8")
    together = threading.Barrier(len(ci_images.IMAGES), timeout=10)
    real_inspect = ci_images.inspect_archive

    def synchronized_inspect(
        archive_path: Path, tree: str | None, expected_digest: str
    ) -> dict[str, str]:
        together.wait()
        return real_inspect(archive_path, tree, expected_digest)

    monkeypatch.setattr(ci_images, "inspect_archive", synchronized_inspect)

    recorded = ci_images.record(tmp_path, SHA, 42, 3)

    assert recorded["tree"] == SHA
    images = cast(dict[str, dict[str, str]], recorded["images"])
    assert tuple(images) == ci_images.IMAGES
    assert all(entry["config_digest"] == config_digest for entry in images.values())
