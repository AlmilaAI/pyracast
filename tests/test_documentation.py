import ast
import os
import re
import shutil
import subprocess
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from fnmatch import fnmatchcase
from functools import cache
from pathlib import Path, PurePosixPath
from urllib.parse import unquote

import pytest

ROOT = Path(__file__).resolve().parents[1]
GIT = shutil.which("git")
DOCUMENT_PATTERNS = (
    "README.md",
    "AGENTS.md",
    "docs/**/*.md",
    ".agents/skills/*/SKILL.md",
    "tests/fixtures/**/README.md",
)
# Ceilings in words, so line length cannot hide growth: cut or split a page that passes one.
AREA_PAGE_WORDS = 800
TOP_LEVEL_PAGE_WORDS = 1400
DEPLOYMENT_WORDS = 3100
# A backticked word that starts with one of these directories is read as a repository path.
TOP_DIRECTORIES = (
    ".agents",
    ".claude",
    ".codex",
    ".github",
    "deploy",
    "docs",
    "infra",
    "scripts",
    "src",
    "tests",
    "web",
)
# A backticked file name below no top directory (`accounts/social.py`) is looked up from each of
# these bases; a slash-free name in the form of a root file (`pyproject.toml`) only at the root.
SHORT_BASES = ("", "src/pyracast/", "web/", "web/src/")
SOURCE_SUFFIXES = frozenset(
    {".py", ".ts", ".tsx", ".js", ".mjs", ".sh", ".yaml", ".yml", ".tf", ".tftpl", ".service"}
    | {".timer", ".sql", ".conf", ".json", ".html", ".txt", ".md", ".css", ".go", ".po", ".toml"}
)
SHORT_PATH = re.compile(r"[\w<{*][\w./<>{},*\[\]-]*")
ROOT_FILE = re.compile(r"[a-z][a-z-]*\.(?:toml|lock|cmd|properties|yaml)|Dockerfile")
# Files that exist only on a host, next to a copy of the tree; none is tracked or ignored here.
HOST_FILES = {
    "deploy/release.env": "the release installer writes it into each release directory",
}
# Code that may spell a non-module `pyracast.` name: a logger, a systemd unit, a container label,
# a browser storage key or the site domain. Ignored paths are skipped and only these suffixes are
# read, which keeps Terraform variables, plans and state out.
CODE_ROOTS = ("src", "web", "deploy", "infra", "scripts", ".github")
CODE_SUFFIXES = frozenset(
    {".py", ".ts", ".tsx", ".js", ".mjs", ".sh", ".yaml", ".yml", ".tf", ".tftpl", ".service"}
    | {".timer", ".sql", ".conf"}
)

FENCE = re.compile(r"^\s*(```|~~~)")
CODE_SPAN = re.compile(r"(`+)(.+?)\1")
LINK = re.compile(r"!?\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
REFERENCE = re.compile(r"^\s{0,3}\[[^\]]+\]:\s*<?(\S+?)>?(?:\s|$)")
HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)(?:\s+#+)?\s*$")
HTML_ANCHOR = re.compile(r"<a\s[^>]*\b(?:id|name)=\"([^\"]+)\"")
SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
LINE_ANCHOR = re.compile(r"^L(\d+)(?:C\d+)?(?:-L(\d+)(?:C\d+)?)?$")
BRACES = re.compile(r"\{([^{}]*,[^{}]*)\}")
PLACEHOLDER = re.compile(r"<[^<>/]+>")
DOTTED = re.compile(r"^pyracast(?:\.[A-Za-z_]\w*)+")


def _lines(document: str, *, fenced: bool = False) -> Iterator[tuple[int, str]]:
    """Prose lines, or with `fenced` the lines inside code fences."""
    inside = False
    for number, line in enumerate((ROOT / document).read_text(encoding="utf-8").splitlines(), 1):
        if FENCE.match(line):
            inside = not inside
        elif inside == fenced:
            yield number, line


def _clean(word: str) -> str:
    word = word.lstrip("(\"'").rstrip(".,;\"'")
    return word.rstrip(")") if word.count(")") > word.count("(") else word


def _words(document: str) -> Iterator[tuple[int, str]]:
    for number, line in _lines(document):
        for span in CODE_SPAN.finditer(line):
            for word in span.group(2).split():
                yield number, _clean(word)


def _fenced_words(document: str) -> Iterator[tuple[int, str]]:
    for number, line in _lines(document, fenced=True):
        for word in line.split():
            yield number, _clean(word)


@cache
def _entries(directory: Path) -> frozenset[str]:
    return frozenset(os.listdir(directory)) if directory.is_dir() else frozenset()


def _exists(relative: PurePosixPath) -> bool:
    """Case-sensitive on every system, so a document passes on Windows only where Ubuntu agrees."""
    current = ROOT
    for part in relative.parts:
        if part not in _entries(current):
            return False
        current /= part
    return True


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


def _ignored(relative: PurePosixPath) -> bool:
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


def _alternatives(path: str) -> list[str]:
    match = BRACES.search(path)
    if match is None:
        return [path]
    return [
        expanded
        for choice in match.group(1).split(",")
        for expanded in _alternatives(path[: match.start()] + choice + path[match.end() :])
    ]


def _path_problem(token: str) -> str | None:
    """A placeholder segment such as `<release>` stands for any name, so it and a glob must match
    at least one entry; a `file::test` node id must name a test function of that file."""
    path, node = _location(token), token.partition("::")[2]
    if path in HOST_FILES:
        return None
    for alternative in _alternatives(path):
        pattern = PLACEHOLDER.sub("*", alternative)
        relative = PurePosixPath(pattern)
        if _ignored(relative):
            continue
        if "*" in pattern or "?" in pattern:
            escaped = pattern.rstrip("/").replace("[", "[[]")
            if not any(ROOT.glob(escaped, case_sensitive=True)):
                return f"no file matches {alternative}"
        elif not _exists(relative):
            return f"{alternative} does not exist"
        elif alternative.endswith("/") and not (ROOT / relative).is_dir():
            return f"{alternative} is not a directory"
    if node and not _exists(PurePosixPath(path)):
        return f"{path} does not exist"
    if node and not re.search(
        rf"^\s*(?:async\s+)?def {re.escape(node.split('::')[-1].split('[')[0])}\(",
        (ROOT / path).read_text(encoding="utf-8"),
        re.MULTILINE,
    ):
        return f"{path} has no test {node}"
    return None


def _location(token: str) -> str:
    return re.sub(r":\d+(?:-\d+)?$", "", token.partition("::")[0])


def _short_path(path: str) -> bool:
    return (
        "/" in path
        and path.split("/")[0] not in TOP_DIRECTORIES
        and SHORT_PATH.fullmatch(path) is not None
        and any(
            PurePosixPath(PLACEHOLDER.sub("x", alternative)).suffix in SOURCE_SUFFIXES
            for alternative in _alternatives(path)
        )
    )


def _word_problem(word: str, *, names: bool = True) -> str | None:
    path = _location(word)
    if path.split("/")[0] in TOP_DIRECTORIES and "/" in path:
        return _path_problem(word)
    if _short_path(path):
        if all(_path_problem(base + word) for base in SHORT_BASES):
            return f"no {path} below the root, {', '.join(SHORT_BASES[1:])}"
        return None
    if ROOT_FILE.fullmatch(path):
        return _path_problem(word)
    if names and DOTTED.match(word):
        return _name_problem(word)
    return None


def _slug(heading: str) -> str:
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", heading)
    text = re.sub(r"<[^>]+>", "", text).replace("`", "").replace("*", "")
    return re.sub(r"[^\w\- ]", "", text.strip().lower()).replace(" ", "-")


@cache
def _anchors(document: str) -> frozenset[str]:
    """GitHub's heading anchors: the slug of each heading, `-1`, `-2` ... for repeats."""
    anchors: set[str] = set()
    seen: dict[str, int] = {}
    for _, line in _lines(document):
        anchors.update(HTML_ANCHOR.findall(line))
        if heading := HEADING.match(line):
            slug = _slug(heading.group(1))
            count = seen.get(slug, 0)
            seen[slug] = count + 1
            anchors.add(f"{slug}-{count}" if count else slug)
    return frozenset(anchors)


def _target(document: str, target: str) -> PurePosixPath | None:
    """The repository path a link of `document` names, or None when it leaves the repository."""
    path = unquote(target.partition("#")[0])
    base = PurePosixPath(document).parent
    resolved = PurePosixPath(path.lstrip("/")) if path.startswith("/") else base / path
    parts: list[str] = []
    for part in resolved.parts if path else PurePosixPath(document).parts:
        if part == "..":
            if not parts:
                return None
            parts.pop()
        elif part != ".":
            parts.append(part)
    return PurePosixPath(*parts)


def _link_problem(document: str, target: str) -> str | None:
    anchor = target.partition("#")[2]
    file = _target(document, target)
    if file is None:
        return f"{target} leaves the repository"
    if not _exists(file):
        return f"{target} does not exist"
    if not anchor:
        return None
    if file.suffix == ".md":
        return None if unquote(anchor) in _anchors(file.as_posix()) else f"{target} has no heading"
    lines = LINE_ANCHOR.match(anchor)
    count = len((ROOT / file).read_text(encoding="utf-8").splitlines())
    if lines is None or max(int(number) for number in lines.groups() if number) > count:
        return f"{target} has no such line"
    return None


def _module(parts: list[str]) -> tuple[Path | None, list[str]]:
    current = PurePosixPath("src")
    for index, part in enumerate(parts):
        if _exists(current / part) and (ROOT / current / part).is_dir():
            current /= part
        elif _exists(current / f"{part}.py"):
            return ROOT / current / f"{part}.py", parts[index + 1 :]
        else:
            return (ROOT / current / "__init__.py" if index > 1 else None), parts[index:]
    return ROOT / current / "__init__.py", []


@cache
def _tree(module: Path) -> ast.Module:
    return ast.parse(module.read_text(encoding="utf-8")) if module.is_file() else ast.Module()


def _definitions(body: list[ast.stmt]) -> Iterator[tuple[str, ast.stmt]]:
    for node in body:
        match node:
            case ast.FunctionDef() | ast.AsyncFunctionDef() | ast.ClassDef():
                yield node.name, node
            case ast.Assign(targets=targets):
                for target in targets:
                    if isinstance(target, ast.Name):
                        yield target.id, node
            case ast.AnnAssign(target=ast.Name(id=name)):
                yield name, node
            case ast.Import(names=names) | ast.ImportFrom(names=names):
                for alias in names:
                    yield (alias.asname or alias.name).split(".")[0], node
            case ast.If(body=inner, orelse=other) | ast.Try(body=inner, orelse=other):
                yield from _definitions([*inner, *other])


def _attribute_problem(module: Path, names: list[str]) -> str | None:
    """Resolves an attribute chain by reading source: module names, class members and names a
    module imports from another `pyracast` module. Importing would need Django and a database."""
    body: list[ast.stmt] = _tree(module).body
    for index, name in enumerate(names):
        found = dict(_definitions(body)).get(name)
        if found is None:
            return f"{name} is not defined in {module.relative_to(ROOT).as_posix()}"
        if isinstance(found, ast.ClassDef):
            body = found.body
        elif isinstance(found, ast.ImportFrom) and (found.module or "").startswith("pyracast"):
            source = next(
                alias.name for alias in found.names if (alias.asname or alias.name) == name
            )
            target, rest = _module([*(found.module or "").split("."), source])
            if target is None:
                return f"{found.module}.{source} is not a module"
            return _attribute_problem(target, [*rest, *names[index + 1 :]])
        elif index < len(names) - 1:
            return f"{name} in {module.relative_to(ROOT).as_posix()} has no members to read"
    return None


@cache
def _code_text() -> str:
    texts: list[str] = []
    for top in CODE_ROOTS:
        for directory, children, files in os.walk(ROOT / top):
            relative = PurePosixPath(Path(directory).relative_to(ROOT).as_posix())
            children[:] = [child for child in children if not _ignored(relative / child)]
            texts.extend(
                (Path(directory) / file).read_text(encoding="utf-8", errors="replace")
                for file in files
                if Path(file).suffix in CODE_SUFFIXES and not _ignored(relative / file)
            )
    return "\n".join([*texts, (ROOT / "Dockerfile").read_text(encoding="utf-8")])


@cache
def _name_problem(token: str) -> str | None:
    """A name that is no module or attribute must be spelled whole by the code itself."""
    name = DOTTED.match(token)
    assert name is not None
    module, rest = _module(name.group().split("."))
    problem = (
        f"{name.group()} is not a module" if module is None else _attribute_problem(module, rest)
    )
    if problem and re.search(rf"(?<![\w.]){re.escape(name.group())}(?!\w|\.\w)", _code_text()):
        return None
    return problem


def _links(document: str) -> Iterator[tuple[int, str]]:
    """Targets of the links and reference definitions in prose, external ones left out."""
    for number, line in _lines(document):
        prose = CODE_SPAN.sub("code", line)
        for target in [*LINK.findall(prose), *REFERENCE.findall(prose)]:
            if not SCHEME.match(target):
                yield number, target


def _problems(document: str) -> list[str]:
    found = [
        f"{document}:{number}: link {problem}"
        for number, target in _links(document)
        if (problem := _link_problem(document, target))
    ]
    for number, word in _words(document):
        if problem := _word_problem(word):
            found.append(f"{document}:{number}: `{word}`: {problem}")
    for number, word in _fenced_words(document):
        if problem := _word_problem(word, names=False):
            found.append(f"{document}:{number}: fenced `{word}`: {problem}")
    return found


def _documentation(paths: Iterable[str]) -> tuple[str, ...]:
    return tuple(
        sorted(
            path
            for path in paths
            if any(PurePosixPath(path).full_match(pattern) for pattern in DOCUMENT_PATTERNS)
            and not _ignored(PurePosixPath(path))
        )
    )


def _tracked() -> list[str]:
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


DOCUMENTS = _documentation(_tracked())


def _index_problems(
    index: str, linked: Iterable[str], pages: Iterable[str], *, once: bool
) -> list[str]:
    counts = Counter(linked)
    problems = []
    for page in sorted(pages):
        if not counts[page]:
            problems.append(f"{index} has no link to {page}")
        elif once and counts[page] > 1:
            problems.append(f"{index} links {page} {counts[page]} times, not once")
    return problems


def _index_links(index: str) -> tuple[list[str], list[str]]:
    """The pages an index links, once per link, and its links that do not resolve."""
    linked, problems = [], []
    for number, target in _links(index):
        if problem := _link_problem(index, target):
            problems.append(f"{index}:{number}: link {problem}")
        elif (path := _target(index, target)) and path.as_posix() != index:
            linked.append(path.as_posix())
    return linked, problems


@dataclass(frozen=True)
class Pointer:
    """Words in code or a fixture that send a reader to a document heading. `holds` is text the
    section under that heading must keep, such as the row an alert names."""

    code: str
    says: str
    document: str
    heading: str
    holds: str = ""


MAINTENANCE = "A release that fails during maintenance"
POINTERS = (
    Pointer(
        "infra/terraform/monitoring.tf",
        "the event's row under Alert events in DEPLOYMENT.md",
        "docs/DEPLOYMENT.md",
        "Alert events",
    ),
    Pointer(
        "infra/terraform/monitoring.tf",
        "the Project access changed row under Other alerts in DEPLOYMENT.md",
        "docs/DEPLOYMENT.md",
        "Other alerts",
        holds="Project access changed",
    ),
    Pointer(
        "deploy/install-release.sh",
        f'See "{MAINTENANCE}" in the deployment guide.',
        "docs/DEPLOYMENT.md",
        MAINTENANCE,
    ),
    Pointer(
        "deploy/release_unit.py",
        f"See '{MAINTENANCE}' in the deployment guide.",
        "docs/DEPLOYMENT.md",
        MAINTENANCE,
    ),
    Pointer(
        "deploy/reset_database.py",
        f"'{MAINTENANCE}' in the deployment guide",
        "docs/DEPLOYMENT.md",
        MAINTENANCE,
    ),
    Pointer(
        "deploy/install-release.sh",
        "the major-upgrade recovery procedure",
        "docs/DEPLOYMENT.md",
        "Major-upgrade recovery",
    ),
    Pointer(
        "scripts/evaluate_tracker_geometry.py",
        'docs/IRRADIANCE.md, "Tracking geometry transfer"',
        "docs/IRRADIANCE.md",
        "Tracking geometry transfer",
    ),
    Pointer(
        "tests/test_tracking.py",
        'docs/IRRADIANCE.md, "Tracking geometry transfer"',
        "docs/IRRADIANCE.md",
        "Tracking geometry transfer",
    ),
    Pointer(
        "tests/fixtures/forecast_method/README.md",
        '`FORECAST_METHOD.md`, "Weather-to-power chain"',
        "docs/FORECAST_METHOD.md",
        "Weather-to-power chain",
    ),
)
STRING_BREAK = re.compile(r"\"\s*\n\s*f?\"")
COMMENT_BREAK = re.compile(r"\n\s*#\s*")


def _spoken(code: str) -> str:
    """Code text as a reader sees it: adjacent string literals and comment lines joined, every
    run of whitespace one space."""
    return " ".join(COMMENT_BREAK.sub(" ", STRING_BREAK.sub("", code)).split())


def _section(text: str, heading: str) -> str | None:
    """The lines under the first heading named `heading`, up to the next one of its level or
    above; None without such a heading."""
    found: list[str] | None = None
    level = 0
    fenced = False
    for line in text.splitlines():
        if FENCE.match(line):
            fenced = not fenced
        elif not fenced and (match := HEADING.match(line)):
            depth = len(line.lstrip()) - len(line.lstrip().lstrip("#"))
            if found is not None and depth <= level:
                break
            if found is None and match.group(1) == heading:
                found, level = [], depth
                continue
        if found is not None:
            found.append(line)
    return None if found is None else "\n".join(found)


def _pointer_problem(pointer: Pointer, code: str, document: str) -> str | None:
    if pointer.says not in _spoken(code):
        return f"{pointer.code} no longer says {pointer.says!r}: update or drop its pointer"
    section = _section(document, pointer.heading)
    if section is None:
        return f"{pointer.document} has no heading {pointer.heading!r}, which {pointer.code} cites"
    if pointer.holds not in section:
        return f"{pointer.document} {pointer.heading!r} no longer holds {pointer.holds!r}"
    return None


def _word_count(text: str) -> int:
    """Words with a letter or digit, so table rules and list marks do not count."""
    return sum(1 for word in text.split() if any(character.isalnum() for character in word))


def _word_ceiling(document: str) -> tuple[str, int] | None:
    path = PurePosixPath(document)
    if path.parent == PurePosixPath("docs/flows"):
        return "an area page", AREA_PAGE_WORDS
    if document == "docs/DEPLOYMENT.md":
        return "the runbook", DEPLOYMENT_WORDS
    if path.parent == PurePosixPath("docs") and path.name != "DATA_MODEL.md":
        return "a top-level page", TOP_LEVEL_PAGE_WORDS
    return None


def _size_problem(document: str, text: str) -> str | None:
    if (ceiling := _word_ceiling(document)) is None:
        return None
    kind, words = ceiling
    if (count := _word_count(text)) <= words:
        return None
    return (
        f"{document} has {count} words, over the ceiling of {words} for {kind}: cut or split the "
        "page; raise the ceiling only with the reason in the commit."
    )


@pytest.mark.parametrize("document", DOCUMENTS)
def test_links_paths_and_names_of_a_document_match_the_tree(document: str) -> None:
    problems = _problems(document)

    assert not problems, "\n".join(problems)


def test_the_checked_pages_are_the_tracked_guides_outside_the_working_notes() -> None:
    tracked = [
        "README.md",
        "AGENTS.md",
        "CLAUDE.md",
        "docs/STACK.md",
        "docs/flows/new-area.md",
        "docs/agents/work/notes.md",
        "docs/json_schema.json",
        ".agents/skills/verify/SKILL.md",
        ".agents/skills/verify/notes.md",
        "tests/fixtures/forecast_method/README.md",
        "tests/fixtures/a/b/README.md",
        "src/README.md",
        "deploy/gateway/LICENSE.md",
    ]

    assert _documentation(tracked) == (
        ".agents/skills/verify/SKILL.md",
        "AGENTS.md",
        "README.md",
        "docs/STACK.md",
        "docs/flows/new-area.md",
        "tests/fixtures/a/b/README.md",
        "tests/fixtures/forecast_method/README.md",
    )
    assert {"README.md", "AGENTS.md", "docs/README.md", "docs/flows/README.md"} <= set(DOCUMENTS)


def test_every_area_page_has_one_link_in_the_area_index() -> None:
    index = "docs/flows/README.md"
    pages = [
        page
        for page in DOCUMENTS
        if PurePosixPath(page).parent == PurePosixPath("docs/flows") and page != index
    ]
    linked, problems = _index_links(index)

    problems += _index_problems(index, linked, pages, once=True)

    assert pages
    assert not problems, "\n".join(problems)


def test_every_top_level_page_is_linked_from_the_documentation_index() -> None:
    index = "docs/README.md"
    pages = [
        page
        for page in DOCUMENTS
        if PurePosixPath(page).parent == PurePosixPath("docs") and page != index
    ]
    linked, problems = _index_links(index)

    problems += _index_problems(index, linked, pages, once=False)

    assert pages
    assert not problems, "\n".join(problems)


def test_an_index_reports_an_orphan_page_and_a_page_with_two_rows() -> None:
    pages = ["docs/flows/a.md", "docs/flows/b.md", "docs/flows/orphan.md"]
    linked = ["docs/flows/a.md", "docs/flows/b.md", "docs/flows/b.md", "docs/ARCHITECTURE.md"]
    index = "docs/flows/README.md"

    assert _index_problems(index, linked, pages, once=True) == [
        f"{index} links docs/flows/b.md 2 times, not once",
        f"{index} has no link to docs/flows/orphan.md",
    ]
    assert _index_problems(index, linked, pages, once=False) == [
        f"{index} has no link to docs/flows/orphan.md"
    ]


@pytest.mark.parametrize(
    "pointer", POINTERS, ids=lambda pointer: f"{pointer.code}:{pointer.heading}"
)
def test_every_heading_that_code_cites_exists_in_its_document(pointer: Pointer) -> None:
    code = (ROOT / pointer.code).read_text(encoding="utf-8")
    document = (ROOT / pointer.document).read_text(encoding="utf-8")

    assert _pointer_problem(pointer, code, document) is None


def test_a_renamed_heading_or_reworded_pointer_is_reported() -> None:
    pointer = Pointer("x.py", "see 'Other alerts' in the guide", "docs/X.md", "Other alerts", "Row")
    code = 'raise Error(\n    "Refused; see \'Other "\n    f"alerts\' in the guide."\n)\n'
    document = "# Guide\n\n## Alerts\n\n### Other alerts\n\n| Row | meaning |\n\n## Restore\n"

    assert _pointer_problem(pointer, code, document) is None
    assert _pointer_problem(pointer, code, document.replace("### Other alerts", "### Others"))
    assert _pointer_problem(pointer, code.replace("guide", "runbook"), document)
    assert _pointer_problem(pointer, code, document.replace("| Row |", "| Line |"))
    moved = document.replace(
        "| Row | meaning |\n\n## Restore\n", "## Restore\n\n| Row | meaning |\n"
    )
    assert _pointer_problem(pointer, code, moved)


def test_a_section_ends_at_the_next_heading_of_its_level_outside_fences() -> None:
    text = "## A\n\n### B\n\n```sh\n# not a heading\n```\n\nb\n\n## C\n\nc\n"

    assert _section(text, "A") == "\n### B\n\n```sh\n# not a heading\n```\n\nb\n"
    assert _section(text, "B") == "\n```sh\n# not a heading\n```\n\nb\n"
    assert _section(text, "not a heading") is None


@pytest.mark.parametrize("document", DOCUMENTS)
def test_every_page_stays_under_the_word_ceiling_of_its_kind(document: str) -> None:
    problem = _size_problem(document, (ROOT / document).read_text(encoding="utf-8"))

    assert problem is None, problem


@pytest.mark.parametrize(
    ("document", "words"),
    [
        ("docs/flows/area.md", AREA_PAGE_WORDS),
        ("docs/flows/README.md", AREA_PAGE_WORDS),
        ("docs/STACK.md", TOP_LEVEL_PAGE_WORDS),
        ("docs/DEPLOYMENT.md", DEPLOYMENT_WORDS),
    ],
)
def test_a_page_over_the_ceiling_of_its_kind_is_reported(document: str, words: int) -> None:
    page = "# Title\n\n| Rule | Reason |\n| --- | --- |\n" + "- word\n" * (words - 3)

    assert _word_count(page) == words
    assert _size_problem(document, page) is None
    assert "cut or split the page" in (_size_problem(document, page + "more\n") or "")


def test_the_generated_data_model_and_pages_outside_docs_have_no_word_ceiling() -> None:
    page = "word " * (DEPLOYMENT_WORDS + 1)

    for document in ("docs/DATA_MODEL.md", "README.md", ".agents/skills/verify/SKILL.md"):
        assert _size_problem(document, page) is None


def test_deployment_sets_the_required_weather_key_before_checking_secrets() -> None:
    deployment = (ROOT / "docs/DEPLOYMENT.md").read_text(encoding="utf-8")
    setup = deployment.split("### 2. Add secrets\n", 1)[1].split("### ", 1)[0]
    command = "uv run --locked python deploy/host_secrets.py"
    assert f"{command} create\n{command} set PYRACAST_OPENMETEO_API_KEY\n{command} check" in setup


def test_every_named_top_directory_is_a_repository_directory() -> None:
    assert [name for name in TOP_DIRECTORIES if not (ROOT / name).is_dir()] == []
    assert [path for path in HOST_FILES if _exists(PurePosixPath(path))] == []


@pytest.mark.parametrize(
    ("heading", "anchor"),
    [
        ("2. Add secrets", "2-add-secrets"),
        ("Database invariants and rollout", "database-invariants-and-rollout"),
        ("`check.py` stages, skips & modes", "checkpy-stages-skips--modes"),
        ("[Flow](flows/x.md) map_name", "flow-map_name"),
    ],
)
def test_heading_anchors_follow_githubs_slug_rule(heading: str, anchor: str) -> None:
    assert _slug(heading) == anchor


@pytest.mark.parametrize(
    ("token", "problem"),
    [
        ("tests/e2e/test_*_spec.py", None),
        ("web/messages/{en,tr}/shell.json", None),
        ("web/src/app/app/w/[tenantId]/layout.tsx", None),
        ("docs/flows/<flow>.md", None),
        ("web/node_modules/.bin/next", None),
        ("deploy/release.env", None),
        ("tests/test_documentation.py:12", None),
        ("tests/test_documentation.py::test_heading_anchors_follow_githubs_slug_rule[x]", None),
        ("docs/flows/<flow>.txt", "no file matches docs/flows/<flow>.txt"),
        ("web/messages/{en,xx}/shell.json", "web/messages/xx/shell.json does not exist"),
        ("docs/readme.md", "docs/readme.md does not exist"),
        ("docs/README.md/", "docs/README.md/ is not a directory"),
        ("tests/test_documentation.py::test_absent", "tests/test_documentation.py has no test"),
        ("web/node_modules/absent.py::test_x", "web/node_modules/absent.py does not exist"),
    ],
)
def test_path_rules_accept_globs_placeholders_and_ignored_outputs_only(
    token: str, problem: str | None
) -> None:
    found = _path_problem(token)

    assert found == problem if problem is None else (found or "").startswith(problem)


@pytest.mark.parametrize(
    ("word", "problem"),
    [
        ("accounts/social.py", None),
        ("features/plant/plant-site.tsx", None),
        ("lib/api/client.ts", None),
        ("messages/{en,tr}/shell.json", None),
        ("rooftop_sites/{site}/forecasts", None),
        ("application/json", None),
        ("pyproject.toml", None),
        ("start.cmd", None),
        ("pylock.*.toml", None),
        ("accounts/absent.py", "no accounts/absent.py below the root, src/pyracast/, web/"),
        ("features/Plant/plant-site.tsx", "no features/Plant/plant-site.tsx below the root"),
        ("pyracast/settings.py", "no pyracast/settings.py below the root"),
        ("project.toml", "project.toml does not exist"),
        ("hooks.lock", "hooks.lock does not exist"),
    ],
)
def test_short_paths_and_root_file_names_must_name_a_file(word: str, problem: str | None) -> None:
    found = _word_problem(word)

    assert found == problem if problem is None else (found or "").startswith(problem)


def test_fenced_code_is_checked_for_paths_but_not_for_names(tmp_path: Path) -> None:
    document = tmp_path / "fenced.md"
    document.write_text(
        "Run it:\n\n```bash\nuv run python scripts/absent.py --name pyracast.absent\n```\n",
        encoding="utf-8",
    )

    assert _problems(str(document)) == [
        f"{document}:4: fenced `scripts/absent.py`: scripts/absent.py does not exist"
    ]


@pytest.mark.parametrize(
    ("token", "resolves"),
    [
        ("pyracast.settings", True),
        ("pyracast.cli.main", True),
        ("pyracast.platform_admin.site.PlatformAdminSite.get_urls", True),
        ("pyracast.security", True),
        ("pyracast.service", True),
        ("pyracast.cli.absent", False),
        ("pyracast.absent", False),
        ("pyracast.platform_admin.site.PlatformAdminSite.absent", False),
        ("pyracast.Settings", False),
        ("pyracast.PLATFORM_ADMIN.site", False),
    ],
)
def test_dotted_names_resolve_by_source_or_by_a_spelling_in_code(
    token: str, resolves: bool
) -> None:
    assert (_name_problem(token) is None) is resolves
