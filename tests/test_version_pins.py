import os
import re
import shlex
import subprocess
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
import yaml

from scripts import start_postgres
from tests.support.documents import DOCUMENTS
from tests.support.workflows import WORKFLOWS

ROOT = WORKFLOWS.parents[1]
VERSION = r"(\d+\.\d+\.\d+)"
IMAGE = re.compile(r"([a-z0-9][a-z0-9./_-]*):([A-Za-z0-9][A-Za-z0-9._-]*)@sha256:([0-9a-f]{64})")
ACTION = re.compile(r"uses:\s*([\w.-]+/[\w./-]+)@(\S+)(?:[ \t]*#[ \t]*(\S+))?")
POSTGRES_UPGRADE_REHEARSAL = "deploy/test-postgres-upgrade.sh"
PREVIOUS_POSTGRES_IMAGE = re.compile(
    r"^previous=postgres:(\d+\.\d+)-alpine\d+\.\d+@sha256:[0-9a-f]{64}$",
    re.MULTILINE,
)
IMAGE_SOURCES = (
    "Dockerfile",
    "web/Dockerfile",
    "deploy/gateway/Dockerfile",
    "deploy/postgres/Dockerfile",
    "deploy/rabbitmq/Dockerfile",
    "deploy/*.yaml",
    "deploy/*.sh",
    ".github/workflows/*.yml",
    "scripts/*.py",
    "README.md",
)
IMAGES: dict[str, tuple[str, tuple[str, ...]]] = {
    "BuildKit": (
        "moby/buildkit",
        (".github/workflows/ci.yml", ".github/workflows/image-rescan.yml"),
    ),
    "Dockerfile syntax": (
        "docker/dockerfile",
        ("Dockerfile", "web/Dockerfile", "deploy/gateway/Dockerfile"),
    ),
    "Go": ("golang", ("deploy/gateway/Dockerfile",)),
    "Node.js": ("node", ("web/Dockerfile",)),
    "PostgreSQL in production and CI": ("postgres", ("deploy/postgres/Dockerfile",)),
    "PostgreSQL upgrade source": ("postgres", (POSTGRES_UPGRADE_REHEARSAL,)),
    "Python": ("python", ("Dockerfile",)),
    "RabbitMQ": ("rabbitmq", ("deploy/rabbitmq/Dockerfile",)),
    "RabbitMQ of the live release's broker": (
        "rabbitmq",
        ("deploy/test-broker-rollback.sh",),
    ),
    "SBOM scanner": ("docker/buildkit-syft-scanner", (".github/workflows/ci.yml",)),
    "Skopeo": ("quay.io/containers/skopeo", ("deploy/oci-images.sh",)),
    "Trivy": ("aquasec/trivy", ("deploy/scan-images.sh",)),
    "actionlint": ("rhysd/actionlint", (".github/workflows/ci.yml",)),
    "distroless C runtime": ("gcr.io/distroless/cc-debian13", ("Dockerfile", "web/Dockerfile")),
    "distroless static runtime": (
        "gcr.io/distroless/static-debian13",
        ("deploy/gateway/Dockerfile",),
    ),
    "uv": ("ghcr.io/astral-sh/uv", ("Dockerfile",)),
}


@dataclass(frozen=True)
class Text:
    path: str
    pattern: str

    def values(self) -> set[str]:
        text = (ROOT / self.path).read_text(encoding="utf-8")
        found = {
            ".".join(match) if isinstance(match, tuple) else match
            for match in re.findall(self.pattern, text, flags=re.MULTILINE)
        }
        assert found, f"{self.path} no longer pins {self.pattern}"
        return found


@dataclass(frozen=True)
class ActionInput:
    path: str
    action: str
    key: str

    def values(self) -> set[str]:
        jobs = yaml.safe_load((ROOT / self.path).read_text(encoding="utf-8"))["jobs"]
        found = {
            str(step["with"][self.key])
            for job in jobs.values()
            for step in job.get("steps", [])
            if str(step.get("uses", "")).startswith(f"{self.action}@")
        }
        assert found, f"{self.path} no longer sets {self.action} {self.key}"
        return found


def action_inputs(action: str, key: str) -> list[ActionInput]:
    return [
        ActionInput(path.relative_to(ROOT).as_posix(), action, key)
        for path in sorted(WORKFLOWS.glob("*.yml"))
        if f"uses: {action}@" in path.read_text(encoding="utf-8")
    ]


PINS: dict[str, list[Text | ActionInput]] = {
    "Python": [
        Text(".python-version", rf"^{VERSION}$"),
        Text("pyproject.toml", rf'requires-python = "=={VERSION}"'),
        Text("Dockerfile", rf"FROM python:{VERSION}-"),
        Text(".github/workflows/ci.yml", rf"--python {VERSION}"),
        Text(".github/workflows/ci.yml", rf"'uv', 'python', '(?:install|find)', '{VERSION}'"),
        Text(".github/workflows/release.yml", rf"--python {VERSION}"),
        Text("deploy/smoke.sh", rf"--python {VERSION}"),
        *(
            text
            for lock in sorted(ROOT.glob("scripts/*.py.lock"))
            for text in (
                Text(f"scripts/{lock.stem}", rf'^# requires-python = "=={VERSION}"$'),
                Text(f"scripts/{lock.name}", rf'^requires-python = "=={VERSION}"$'),
            )
        ),
        Text(POSTGRES_UPGRADE_REHEARSAL, rf"(?:--python|uv python find) {VERSION}"),
        Text("README.md", rf"CPython \*\*{VERSION}\*\*"),
        Text("README.md", rf"--python {VERSION}"),
        Text("AGENTS.md", rf"CPython {VERSION}"),
        Text("docs/DEPLOYMENT.md", rf"Python {VERSION} and uv"),
        Text("docs/STACK.md", rf"CPython {VERSION}"),
    ],
    "Python feature release": [
        Text("pyproject.toml", r'^target-version = "py(\d)(\d+)"'),
        Text("pyproject.toml", r'^python_version = "(\d+\.\d+)"'),
        Text("sonar-project.properties", r"^sonar\.python\.version=(\d+\.\d+)$"),
        Text("Dockerfile", r"/usr/local/bin/python(\d+\.\d+) "),
    ],
    "uv": [
        *action_inputs("astral-sh/setup-uv", "version"),
        Text("Dockerfile", rf"ghcr\.io/astral-sh/uv:{VERSION}@"),
        Text("docs/STACK.md", rf"; uv {VERSION}"),
    ],
    "Node.js": [Text("web/Dockerfile", rf"FROM node:{VERSION}-")],
    "Node.js local floor": [
        Text("web/package.json", rf'"node": ">={VERSION}"'),
        Text("scripts/dev.py", rf"Node\.js {VERSION}"),
        Text("scripts/dev.py", r"< \((\d+), (\d+), (\d+)\)"),
        Text("README.md", rf"Node\.js \*\*{VERSION}\+\*\*"),
        Text("docs/STACK.md", rf"; {VERSION} is the local floor"),
    ],
    "PostgreSQL in production and CI": [
        Text("deploy/postgres/Dockerfile", r"FROM postgres:(\d+\.\d+)-"),
        Text("docs/DEPLOYMENT.md", r"PostgreSQL (\d+\.\d+) on Alpine"),
        Text("docs/STACK.md", r"PostgreSQL (\d+\.\d+) in every cluster"),
    ],
    "RabbitMQ": [Text("deploy/rabbitmq/Dockerfile", rf"^FROM rabbitmq:{VERSION}@")],
    "Traefik": [Text("deploy/gateway/go.mod", rf"github\.com/traefik/traefik/v3 v{VERSION}")],
    "Go": [Text("deploy/gateway/Dockerfile", rf"FROM golang:{VERSION}-")],
    "Terraform": [
        Text(".github/workflows/ci.yml", rf"terraform_version: {VERSION}"),
        Text("infra/terraform/versions.tf", rf'required_version = "= {VERSION}"'),
        Text("docs/STACK.md", rf"Terraform {VERSION}"),
    ],
    "Trivy": [
        Text("deploy/scan-images.sh", rf"aquasec/trivy:{VERSION}@"),
        Text("docs/STACK.md", rf"Trivy {VERSION}"),
    ],
}


def pinned(name: str) -> dict[str, set[str]]:
    found: dict[str, set[str]] = defaultdict(set)
    for location in PINS[name]:
        found[location.path] |= location.values()
    return dict(found)


def single(name: str) -> str:
    (version,) = set[str]().union(*pinned(name).values())
    return version


def release(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


@pytest.mark.parametrize("name", sorted(PINS))
def test_every_location_of_a_pinned_version_names_the_same_version(name: str) -> None:
    found = pinned(name)

    assert len(set[str]().union(*found.values())) == 1, found


def test_the_python_feature_release_follows_the_pinned_interpreter() -> None:
    assert single("Python").rsplit(".", 1)[0] == single("Python feature release")


# docs/STACK.md names these by release line; Dependabot moves the one exact location.
RELEASE_LINES = {
    "Node.js": Text("docs/STACK.md", r"Node\.js (\d+) \(image and CI"),
    "Go": Text("docs/STACK.md", r"Go (\d+\.\d+)(?![\d.])"),
    "Traefik": Text("docs/STACK.md", r"Traefik (\d+)(?![\d.])"),
    "RabbitMQ": Text("docs/STACK.md", r"RabbitMQ (\d+)(?![\d.])"),
}


@pytest.mark.parametrize("name", sorted(RELEASE_LINES))
def test_the_stack_reference_names_the_release_line_of_each_single_pin(name: str) -> None:
    (location,) = pinned(name)
    line = RELEASE_LINES[name].values()

    assert line == {".".join(single(name).split(".")[: 2 if name == "Go" else 1])}, location


def test_the_gateway_module_needs_at_most_the_go_release_of_its_build_image() -> None:
    (directive,) = Text("deploy/gateway/go.mod", r"^go (\d+\.\d+(?:\.\d+)?)$").values()
    image = single("Go")

    assert release(directive)[:2] == release(image)[:2]
    assert release(directive) <= release(image)


PINNED_IMAGE_READ = re.compile(
    r'^\s*image=\$\(python3 (\S*)deploy/pinned_image\.py"? (.+)\)$', re.M
)
IMAGE_CONSUMERS = {
    (".github/workflows/ci.yml", "", "Dockerfile python --stage base"): 2,
    (".github/workflows/ci.yml", "", "deploy/rabbitmq/Dockerfile rabbitmq"): 1,
    ("deploy/scan-images.sh", '"$root/', '"$root/Dockerfile" python --stage base'): 1,
    ("README.md", "", "deploy/rabbitmq/Dockerfile rabbitmq"): 1,
}


def test_every_consumer_of_the_python_and_rabbitmq_images_reads_their_dockerfile() -> None:
    reads: dict[tuple[str, str, str], int] = defaultdict(int)
    for path in IMAGE_SOURCES:
        for source in sorted(ROOT.glob(path)):
            text = source.read_text(encoding="utf-8")
            for prefix, arguments in PINNED_IMAGE_READ.findall(text):
                reads[source.relative_to(ROOT).as_posix(), prefix, arguments] += 1

    assert dict(reads) == IMAGE_CONSUMERS


NODE_RELEASE_RUN = (
    "version=$(python3 deploy/pinned_image.py web/Dockerfile node --stage base --release)\n"
    'echo "version=$version" >> "$GITHUB_OUTPUT"\n'
)
AFTER_NODE_RELEASE = "${{ !cancelled() && steps.node_release.outcome == 'success' }}"


def node_setups() -> list[tuple[str, list[dict[str, Any]], int]]:
    found: list[tuple[str, list[dict[str, Any]], int]] = []
    for path in sorted(WORKFLOWS.glob("*.yml")):
        jobs = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]
        for name, job in jobs.items():
            steps = job.get("steps", [])
            found.extend(
                (f"{path.name} {name}", steps, index)
                for index, step in enumerate(steps)
                if str(step.get("uses", "")).startswith("actions/setup-node@")
            )
    return found


def test_every_node_setup_takes_the_release_the_step_before_it_read_from_the_web_image() -> None:
    setups = node_setups()

    assert {job for job, _, _ in setups} >= {"ci.yml audit", "dependency-audit.yml audit"}
    for job, steps, index in setups:
        setup = steps[index]
        (reader,) = [step for step in steps[:index] if step.get("id") == "node_release"]
        assert setup["with"]["node-version"] == "${{ steps.node_release.outputs.version }}", job
        assert setup["if"] == AFTER_NODE_RELEASE, job
        assert reader["run"] == NODE_RELEASE_RUN, job
        assert reader["working-directory"] == "${{ github.workspace }}", job
        assert reader["if"] == "${{ !cancelled() && steps.checkout.outcome == 'success' }}", job
        python = [step for step in steps if step.get("id") == "python"]
        assert all("node" not in step["if"] for step in python), job


def test_the_local_node_floor_admits_the_pinned_node_of_the_same_major() -> None:
    floor, pinned_node = release(single("Node.js local floor")), release(single("Node.js"))

    assert floor <= pinned_node
    assert floor[0] == pinned_node[0]


def test_development_postgresql_keeps_the_data_location_of_the_production_major() -> None:
    major = single("PostgreSQL in production and CI").split(".")[0]
    start_postgres = (ROOT / "scripts/start_postgres.py").read_text(encoding="utf-8")

    assert f'"/var/lib/postgresql/{major}/docker"' in start_postgres


SHELL_SEPARATORS = frozenset({"&&", "||", ";", "|", "{", "}"})


def apk_commands(dockerfile: str) -> list[list[str]]:
    commands = []
    for instruction in dockerfile.replace("\\\n", " ").splitlines():
        run = re.fullmatch(r"\s*RUN\s+(?:--\S+\s+)*(.*)", instruction, re.I)
        if run is None:
            continue
        command: list[str] = []
        for token in [*shlex.shlex(run[1], posix=True, punctuation_chars=True), ";"]:
            if token not in SHELL_SEPARATORS:
                command.append(token)
                continue
            if command[:1] == ["apk"]:
                commands.append(command)
            command = []
    return commands


def uncached_pinned_install(command: list[str]) -> bool:
    packages = command[3:]
    return (
        command[:3] == ["apk", "add", "--no-cache"]
        and bool(packages)
        and all(re.fullmatch(r"[a-z0-9][\w.+-]*>=\d[\w.]*-r\d+", package) for package in packages)
    )


@pytest.mark.parametrize(
    ("dockerfile", "commands"),
    [
        ("RUN apk add --no-cache 'a>=1-r0'", [["apk", "add", "--no-cache", "a>=1-r0"]]),
        ("run apk add b", [["apk", "add", "b"]]),
        ("RUN\tapk add b", [["apk", "add", "b"]]),
        ("  RUN apk \\\n  add b", [["apk", "add", "b"]]),
        ("RUN make apkindex", []),
        ("RUN true && apk add b", [["apk", "add", "b"]]),
        ("RUN --mount=type=cache,target=/var/cache/apk apk add b", [["apk", "add", "b"]]),
        ("RUN apk add b; apk add c | tee log || true", [["apk", "add", "b"], ["apk", "add", "c"]]),
        ("RUN add() { apk add b; } && { add || add; }", [["apk", "add", "b"]]),
        ("RUN echo apk", []),
        ("# RUN apk add b", []),
    ],
)
def test_apk_commands_are_run_instructions_whose_command_is_apk(
    dockerfile: str, commands: list[list[str]]
) -> None:
    assert apk_commands(dockerfile) == commands


@pytest.mark.parametrize(
    "command",
    [
        "apk add 'a>=1-r0'",
        "apk add --no-cache",
        "apk add --no-cache a",
        "apk add --no-cache --allow-untrusted 'a>=1-r0'",
        "apk add --no-cache 'a>=1-r0' --repository=https://example.com",
        "apk add --no-cache 'a>=1-r0' && apk upgrade",
        "apk upgrade --no-cache 'a>=1-r0'",
        "true && apk add b",
        "--mount=type=cache,target=/var/cache/apk apk add b",
    ],
)
def test_an_install_outside_the_supported_form_is_refused(command: str) -> None:
    commands = apk_commands(f"RUN {command}")

    assert commands
    assert not all(uncached_pinned_install(found) for found in commands)


def test_the_postgresql_image_adds_packages_uncached_at_a_quoted_minimum_version() -> None:
    commands = apk_commands((ROOT / "deploy/postgres/Dockerfile").read_text(encoding="utf-8"))

    assert commands
    for command in commands:
        assert uncached_pinned_install(command), command


PRIVATE_SOURCE_LIST_APT_OPTIONS = (
    "-o Dir::Etc::SourceList=/tmp/security.list -o Dir::Etc::SourceParts=/dev/null"
)


def test_the_broker_image_reads_the_security_host_then_a_dated_snapshot() -> None:
    dockerfile = (ROOT / "deploy/rabbitmq/Dockerfile").read_text(encoding="utf-8")
    apt_options = re.findall(r"apt-get((?: -o \S+)*)", dockerfile)
    source_lines = re.findall(r'\bdeb (?:\[[^]]*\] )?(\S+ \S+ [^\s"]+)', dockerfile)
    package_sources = re.findall(r"\w+://[^\s;]+", dockerfile)
    index_updates = re.findall(r"apt update\b(?: --error-on=any)?", dockerfile)

    assert apt_options
    for options in apt_options:
        assert PRIVATE_SOURCE_LIST_APT_OPTIONS in options, options
    assert source_lines == ["$1 resolute-security main"]
    assert len(package_sources) == 2, package_sources
    security_host, snapshot = package_sources
    assert security_host == "https://security.ubuntu.com/ubuntu"
    assert re.fullmatch(r"https://snapshot\.ubuntu\.com/ubuntu/\d{8}T\d{6}Z", snapshot), snapshot
    assert "archive.ubuntu.com" not in dockerfile
    assert "http://" not in dockerfile
    assert index_updates == ["apt update --error-on=any"]


DEBIAN_SOURCES = """\
URIs: http://deb.debian.org/debian
Suites: trixie trixie-updates

URIs: http://deb.debian.org/debian-security
Suites: trixie-security
"""
DEBIAN_PACKAGES = re.compile(r"(?ms)^RUN ((?:install|upgrade)\(\) .*?) \\\n    && (?:rm|mkdir) ")
APT_REACHING_ONLY = """\
#!/bin/sh
echo "$1" >> "$APT_CALLS"
grep -q '^URIs: http://{reachable}/' "$APT_SOURCES" || exit 100
"""


@pytest.mark.parametrize(
    ("reachable", "sources", "tries"),
    [
        ("deb.debian.org", ["/debian", "/debian-security"], 1),
        ("snapshot.debian.org", ["/archive/debian/NOW", "/archive/debian-security/NOW"], 2),
    ],
    ids=["mirror", "archive"],
)
def test_debian_packages_come_from_the_archive_only_when_the_mirror_fails(
    tmp_path: Path, reachable: str, sources: list[str], tries: int
) -> None:
    instructions = [
        instruction
        for dockerfile in ("Dockerfile", "web/Dockerfile")
        for instruction in DEBIAN_PACKAGES.findall((ROOT / dockerfile).read_text(encoding="utf-8"))
    ]
    apt = tmp_path / "apt-get"
    apt.write_text(APT_REACHING_ONLY.format(reachable=reachable), encoding="utf-8")
    apt.chmod(0o755)
    listed = tmp_path / "debian.sources"
    calls = tmp_path / "calls"

    assert len(instructions) == 3
    for instruction in instructions:
        listed.write_text(DEBIAN_SOURCES, encoding="utf-8")
        calls.write_text("", encoding="utf-8")
        subprocess.run(  # noqa: S603 -- a tracked image instruction with a stand-in apt-get.
            ["/bin/sh", "-c", instruction.replace("/etc/apt/sources.list.d", str(tmp_path))],
            env={
                "PATH": f"{tmp_path}:/usr/bin:/bin",
                "APT_CALLS": str(calls),
                "APT_SOURCES": str(listed),
            },
            check=True,
            timeout=10,
        )

        paths = re.findall(
            rf"^URIs: http://{re.escape(reachable)}(/\S+)$", listed.read_text(), re.M
        )
        assert [re.sub(r"\d{8}T\d{6}Z", "NOW", path) for path in paths] == sources
        assert calls.read_text().split().count("update") == tries


@pytest.mark.parametrize(
    ("reachable", "tries"),
    [("dl-cdn.alpinelinux.org", 1), ("mirrors.edge.kernel.org", 2)],
    ids=["own server", "mirror"],
)
def test_alpine_packages_come_from_the_mirror_only_when_the_own_server_fails(
    tmp_path: Path, reachable: str, tries: int
) -> None:
    dockerfile = (ROOT / "deploy/postgres/Dockerfile").read_text(encoding="utf-8")
    (instruction,) = re.findall(r"(?ms)^RUN (add\(\) .*?)\n(?=COPY )", dockerfile)
    repositories = tmp_path / "repositories"
    repositories.write_text(
        "https://dl-cdn.alpinelinux.org/alpine/v3.24/main\n"
        "https://dl-cdn.alpinelinux.org/alpine/v3.24/community\n",
        encoding="utf-8",
    )
    calls = tmp_path / "calls"
    apk = tmp_path / "apk"
    apk.write_text(
        f'#!/bin/sh\necho "$1" >> "{calls}"\ngrep -q "//{reachable}/" "{repositories}"\n',
        encoding="utf-8",
    )
    apk.chmod(0o755)

    subprocess.run(  # noqa: S603 -- a tracked image instruction with a stand-in apk.
        ["/bin/sh", "-c", instruction.replace("/etc/apk/repositories", str(repositories))],
        env={"PATH": f"{tmp_path}:/usr/bin:/bin"},
        check=True,
        timeout=10,
    )

    assert repositories.read_text(encoding="utf-8").splitlines() == [
        f"https://{reachable}/alpine/v3.24/main",
        f"https://{reachable}/alpine/v3.24/community",
    ]
    assert calls.read_text(encoding="utf-8").split() == ["add"] * tries


def test_no_image_reads_debian_packages_without_the_fallback() -> None:
    for dockerfile in ("Dockerfile", "web/Dockerfile", "deploy/gateway/Dockerfile"):
        text = (ROOT / dockerfile).read_text(encoding="utf-8")
        guarded = "".join(DEBIAN_PACKAGES.findall(text))
        assert text.count("apt-get") == guarded.count("apt-get"), dockerfile


def test_ci_clusters_run_the_production_postgresql_image() -> None:
    dockerfile = (ROOT / "deploy/postgres/Dockerfile").read_text(encoding="utf-8")
    production = re.search(r"^FROM (postgres:\S+)$", dockerfile, re.M)

    assert production
    assert start_postgres.production_image() == production[1]
    assert start_postgres.PRODUCTION_DOCKERFILE == ROOT / "deploy/postgres/Dockerfile"


def postgresql_minors(text: str) -> set[str]:
    return set(
        re.findall(
            r"postgres(?:ql)?[\W_]{0,12}(?:v|version[\W_]{1,12})?(\d+\.\d+)(?!\d)", text, re.I
        )
    )


@pytest.mark.parametrize(
    "text", ["FROM postgres:18.6-alpine", "PostgreSQL: 18.6", "the PostgreSQL (18.6) client"]
)
def test_a_postgresql_minor_is_read_from_an_image_source(text: str) -> None:
    assert postgresql_minors(text) == {"18.6"}


def postgresql_text(page: str) -> str:
    """The lines of a page that name PostgreSQL, and every line of a section whose heading does."""
    found: list[str] = []
    section = 0
    fenced = False
    for line in page.splitlines():
        if re.match(r"\s*(```|~~~)", line):
            fenced = not fenced
        heading = None if fenced else re.match(r"(#{1,6}) ", line)
        if heading and (section == 0 or len(heading[1]) <= section):
            section = len(heading[1]) if re.search(r"postgres", line, re.I) else 0
        if section or re.search(r"postgres", line, re.I):
            found.append(line)
    return "\n".join(found)


def page_postgresql_minors(page: str, major: str) -> set[str]:
    """Every version after the product's name anywhere in a page, whatever its major, and every
    minor of `major` in its PostgreSQL text; other numbers (React, the driver, linked framework
    releases) are not server versions."""
    text = postgresql_text(page)
    return postgresql_minors(page) | {
        f"{found}.{minor}"
        for found, minor in re.findall(r"(?<!\d)(?<!\d\.)(\d+)\.(\d+)(?!\d)", text)
        if found == major
    }


def with_postgresql_line(line: str, section: str = "PostgreSQL") -> tuple[str, str, str]:
    """A stack page with `line` in the section named `section`, or in place of the version cell's
    start when `line` begins with it; `{other}` is another minor of the production major, `{older}`
    a minor of the previous major. Frontend lines name the production major of another product."""
    production = single("PostgreSQL in production and CI")
    major = production.split(".")[0]
    other = f"{major}.{int(production.split('.')[1]) + 1}"
    filled = line.format(
        major=major, other=other, older=f"{int(major) - 1}.9", production=production
    )
    cell = f"PostgreSQL {production} in every cluster"

    def placed(name: str) -> str:
        return filled if name == section and not filled.startswith(cell) else ""

    page = "\n".join(
        [
            "# Stack",
            "",
            "| Part | Release line |",
            "| --- | --- |",
            f"| PostgreSQL | {filled if filled.startswith(cell) else cell}; psycopg 3.3 |",
            f"| Frontend | React {major}.3; Next.js 16.5 |",
            "",
            "## PostgreSQL",
            "",
            placed("PostgreSQL"),
            "",
            "```sh",
            "# a comment, not a heading",
            "```",
            "",
            "### Backups",
            "",
            placed("Backups"),
            "",
            "## Frontend",
            "",
            f"React {major}.2 and later render the screens.",
            placed("Frontend"),
            "",
        ]
    )
    return page, other, major


@pytest.mark.parametrize(
    ("line", "section"),
    [
        ("Development runs **PostgreSQL** **{other}**.", "PostgreSQL"),
        ("Development runs PostgreSQL `{other}`.", "PostgreSQL"),
        ("| Backups | PostgreSQL **{other}** dumps |", "PostgreSQL"),
        ("the PostgreSQL ({other}) client", "PostgreSQL"),
        ("- Development runs {other}.1.", "PostgreSQL"),
        ("Clusters run *pg{other}*.", "PostgreSQL"),
        ("PostgreSQL {production} in every cluster, development {other}", "PostgreSQL"),
        ("- Development runs {other}.1.", "Backups"),
        ("Backups restore into PostgreSQL {other}.", "Frontend"),
        ("Local PostgreSQL clusters run {other} too.", "Frontend"),
    ],
)
def test_another_minor_of_the_production_major_in_the_postgresql_text_of_a_page_is_read(
    line: str, section: str
) -> None:
    page, other, major = with_postgresql_line(line, section)

    assert other in page_postgresql_minors(page, major)


@pytest.mark.parametrize(
    "line",
    [
        "Development runs PostgreSQL {older}.",
        "Development runs **PostgreSQL** `{older}`.",
        "Development runs **PostgreSQL** **{older}**.",
        "Development runs PostgreSQL\n{older} with the same settings.",
        "PostgreSQL {production} in every cluster, development PostgreSQL {older}",
        "PostgreSQL {production} in every cluster, development **PostgreSQL** **{older}**",
        "Development runs _PostgreSQL_ (`{older}`).",
        "Development runs PostgreSQL v{older}.",
        "Development runs PostgreSQL version {older}.",
        "Development runs _PostgreSQL_\n    __{older}__ with the same settings.",
        "PostgreSQL {production} in every cluster, development _PostgreSQL_ (`{older}`)",
        "PostgreSQL {production} in every cluster, development PostgreSQL v{older}",
    ],
)
@pytest.mark.parametrize("section", ["PostgreSQL", "Frontend"])
def test_a_version_after_the_postgresql_name_anywhere_in_a_page_is_read_whatever_its_major(
    line: str, section: str
) -> None:
    page, _, major = with_postgresql_line(line, section)

    assert f"{int(major) - 1}.9" in page_postgresql_minors(page, major)


@pytest.mark.parametrize(
    ("line", "section"),
    [
        ("[PostgreSQL docs](https://www.postgresql.org/docs/{major}/index.html)", "PostgreSQL"),
        ("psycopg 3.3.9 is the driver", "PostgreSQL"),
        ("moving within {major}.x needs no dump", "PostgreSQL"),
        ("React {other} is the next release line.", "Frontend"),
    ],
)
def test_a_major_a_link_the_driver_or_another_product_names_no_other_postgresql_minor(
    line: str, section: str
) -> None:
    page, _, major = with_postgresql_line(line, section)

    assert page_postgresql_minors(page, major) == {single("PostgreSQL in production and CI")}


def test_no_image_source_names_another_postgresql_minor() -> None:
    production = single("PostgreSQL in production and CI")

    different: set[tuple[str, str]] = set()
    for pattern in IMAGE_SOURCES:
        for path in ROOT.glob(pattern):
            relative = path.relative_to(ROOT).as_posix()
            source = path.read_text(encoding="utf-8")
            if relative == POSTGRES_UPGRADE_REHEARSAL:
                source = PREVIOUS_POSTGRES_IMAGE.sub("", source, count=1)
            different.update(
                (relative, version) for version in postgresql_minors(source) - {production}
            )
    assert different == set()


def test_postgresql_upgrade_source_pins_the_previous_major() -> None:
    production = single("PostgreSQL in production and CI")
    source = (ROOT / POSTGRES_UPGRADE_REHEARSAL).read_text(encoding="utf-8")
    (previous,) = PREVIOUS_POSTGRES_IMAGE.findall(source)

    assert int(previous.split(".")[0]) == int(production.split(".")[0]) - 1


@pytest.mark.parametrize("document", DOCUMENTS)
def test_no_document_names_another_postgresql_minor(document: str) -> None:
    production = single("PostgreSQL in production and CI")
    page = (ROOT / document).read_text(encoding="utf-8")

    assert page_postgresql_minors(page, production.split(".")[0]) <= {production}


def python_releases(text: str) -> set[str]:
    return set(re.findall(rf"(?<![\w.])c?python[\s*`]*{VERSION}", text, re.I))


@pytest.mark.parametrize(
    ("text", "releases"),
    [
        ("Use CPython **3.15.1** and uv.", {"3.15.1"}),
        ("uv venv --python 3.15.1", {"3.15.1"}),
        ("Python `3.15.1` and uv", {"3.15.1"}),
        ("python3 deploy/host_secrets.py 1.2.3", set()),
        ("The Python 3.15 feature release", set()),
        ("psycopg 3.3.9 is the driver", set()),
    ],
)
def test_a_cpython_release_is_read_after_the_interpreter_name(
    text: str, releases: set[str]
) -> None:
    assert python_releases(text) == releases


@pytest.mark.parametrize("document", DOCUMENTS)
def test_no_document_names_another_cpython_release(document: str) -> None:
    page = (ROOT / document).read_text(encoding="utf-8")

    assert python_releases(page) <= {single("Python")}


def test_the_build_backend_range_admits_the_pinned_uv() -> None:
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'"uv_build>=(\d+\.\d+\.\d+),<(\d+\.\d+)"', pyproject)
    assert match is not None
    uv = release(single("uv"))

    assert release(match[1]) <= uv
    assert uv[:2] < release(match[2])


def pinned_images() -> list[tuple[str, str, str, str]]:
    return [
        (match[1], match[2], match[3], path.relative_to(ROOT).as_posix())
        for pattern in IMAGE_SOURCES
        for path in sorted(ROOT.glob(pattern))
        for match in IMAGE.finditer(path.read_text(encoding="utf-8"))
    ]


def image_references(image: str, path: str) -> set[str]:
    text = (ROOT / path).read_text(encoding="utf-8")
    pattern = rf"(?<![\w./-]){re.escape(image)}(?::[A-Za-z0-9][\w.-]*)?(?:@[\w:]+)?"
    return set(re.findall(pattern, text)) - {image}


# The rollback rehearsal pins the base of the live release's broker, which a person moves after
# each broker release; the same tag may since have a newer digest.
LIVE_BROKER_BASE = "deploy/test-broker-rollback.sh"


def test_every_image_tag_resolves_to_one_digest() -> None:
    digests: dict[tuple[str, str], set[str]] = defaultdict(set)
    for name, tag, digest, path in pinned_images():
        if path != LIVE_BROKER_BASE:
            digests[name, tag].add(digest)

    assert {image: found for image, found in digests.items() if len(found) != 1} == {}


def test_the_image_table_lists_every_location_of_a_pinned_image() -> None:
    assert {(name, path) for name, _, _, path in pinned_images()} == {
        (image, path) for image, paths in IMAGES.values() for path in paths
    }


@pytest.mark.parametrize("name", sorted(IMAGES))
def test_every_location_of_an_image_names_the_same_tag_and_digest(name: str) -> None:
    image, paths = IMAGES[name]
    found = {path: image_references(image, path) for path in paths}
    references = set[str]().union(*found.values())

    assert all(found.values()), found
    assert len(references) == 1, found
    (reference,) = references
    assert IMAGE.fullmatch(reference), found


def test_every_action_is_pinned_to_one_commit_and_release() -> None:
    actions: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for path in sorted(WORKFLOWS.glob("*.yml")):
        for action, commit, version in ACTION.findall(path.read_text(encoding="utf-8")):
            actions[action].add((commit, version))

    assert {"actions/checkout", "astral-sh/setup-uv"} <= set(actions)
    assert {
        action: pins
        for action, pins in actions.items()
        if len(pins) != 1
        or not all(re.fullmatch(r"[0-9a-f]{40}", commit) and version for commit, version in pins)
    } == {}


# Dependency, build and cache directories hold manifests of other projects.
UNOWNED = frozenset(
    {
        ".dev",
        ".git",
        ".terraform",
        ".venv",
        "__pycache__",
        "htmlcov",
        "node_modules",
        "secrets",
        "staticfiles",
    }
)


def repository_files() -> list[PurePosixPath]:
    found: list[PurePosixPath] = []
    for directory, subdirectories, files in os.walk(ROOT):
        subdirectories[:] = [
            name
            for name in subdirectories
            if name not in UNOWNED and not name.startswith((".next", ".mypy", ".ruff", ".pytest"))
        ]
        relative = Path(directory).relative_to(ROOT).as_posix()
        found.extend(PurePosixPath(relative, name) for name in files)
    return found


def ecosystem(path: PurePosixPath) -> str | None:
    if path.parent.as_posix() == ".github/workflows":
        return "github-actions"
    if path.name == "go.mod":
        requires = re.search(r"^require\b", (ROOT / path).read_text(encoding="utf-8"), re.M)
        return "gomod" if requires else None
    if path.suffix == ".tf":
        return "terraform"
    if path.name == "compose.yaml":
        pins = IMAGE.search((ROOT / path).read_text(encoding="utf-8"))
        return "docker-compose" if pins else None
    manifests = {"Dockerfile": "docker", "package.json": "npm", "uv.lock": "uv"}
    return manifests.get(path.name)


def used_ecosystems() -> set[tuple[str, str]]:
    used: set[tuple[str, str]] = set()
    for path in repository_files():
        if (name := ecosystem(path)) is None:
            continue
        root = name == "github-actions" or path.parent == PurePosixPath(".")
        used.add((name, "/" if root else f"/{path.parent}"))
    return used


def dependabot_updates() -> list[dict[str, Any]]:
    updates: list[dict[str, Any]] = yaml.safe_load(
        (ROOT / ".github/dependabot.yml").read_text(encoding="utf-8")
    )["updates"]
    return updates


def test_dependabot_updates_every_ecosystem_the_repository_uses() -> None:
    covered = {
        (update["package-ecosystem"], directory)
        for update in dependabot_updates()
        for directory in update.get("directories", [update.get("directory")])
    }
    used = used_ecosystems()

    assert {name for name, _ in used} == {
        "docker",
        "github-actions",
        "gomod",
        "npm",
        "terraform",
        "uv",
    }
    assert used - covered == set()
    assert covered <= used


def test_dependabot_updates_the_base_image_of_each_support_image_the_release_builds() -> None:
    (docker,) = [
        update for update in dependabot_updates() if update["package-ecosystem"] == "docker"
    ]

    assert {"/deploy/postgres", "/deploy/rabbitmq"} <= set(docker["directories"])


def test_dependabot_leaves_the_uv_image_to_an_update_of_every_uv_pin() -> None:
    (docker,) = [
        update for update in dependabot_updates() if update["package-ecosystem"] == "docker"
    ]

    assert {"dependency-name": "astral-sh/uv"} in docker["ignore"]


def test_every_dependabot_update_waits_out_a_cooldown_before_it_can_release() -> None:
    updates = dependabot_updates()

    assert updates
    assert [
        update["package-ecosystem"]
        for update in updates
        if update.get("cooldown", {}).get("default-days", 0) < 5
    ] == []


def dependabot_configuration() -> dict[str, Any]:
    configuration: dict[str, Any] = yaml.safe_load(
        (ROOT / ".github/dependabot.yml").read_text(encoding="utf-8")
    )
    return configuration


def docker_ignores() -> dict[str, list[str]]:
    (docker,) = [
        update for update in dependabot_updates() if update["package-ecosystem"] == "docker"
    ]
    return {item["dependency-name"]: item.get("update-types", []) for item in docker["ignore"]}


EVERY_UPDATE_TYPE = [
    "version-update:semver-major",
    "version-update:semver-minor",
    "version-update:semver-patch",
]


def test_dependabot_opens_one_pull_request_a_month_for_every_ecosystem() -> None:
    configuration = dependabot_configuration()

    for update in configuration["updates"]:
        name = update["package-ecosystem"]
        assert "schedule" not in update, name
        assert "groups" not in update, name
        assert update.get("multi-ecosystem-group") == "dependencies", name
        assert update.get("patterns") == ["*"], name
    assert configuration.get("multi-ecosystem-groups") == {
        "dependencies": {
            "schedule": {"interval": "monthly", "time": "05:00", "timezone": "Europe/Istanbul"}
        }
    }


def test_uv_and_npm_majors_wait_two_weeks() -> None:
    cooldowns = {update["package-ecosystem"]: update["cooldown"] for update in dependabot_updates()}

    for name in ["uv", "npm"]:
        assert cooldowns[name].get("semver-major-days", 0) >= 14, name


def test_dependabot_moves_only_the_digest_of_an_image_a_person_versions() -> None:
    ignores = docker_ignores()

    for image in ["python", "postgres", "rabbitmq"]:
        assert ignores[image] == EVERY_UPDATE_TYPE, image
    assert ignores["node"] == ["version-update:semver-major"]
    assert ignores["astral-sh/uv"] == []


def test_every_dependabot_ignore_states_its_reason() -> None:
    lines = (ROOT / ".github/dependabot.yml").read_text(encoding="utf-8").splitlines()
    ignored = [
        index for index, line in enumerate(lines) if line.lstrip().startswith("- dependency-name:")
    ]

    assert ignored
    assert [
        lines[index] for index in ignored if not lines[index - 1].lstrip().startswith("#")
    ] == []
