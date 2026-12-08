import argparse
import ast
import os
import re
from collections.abc import Iterable, Iterator
from pathlib import Path

import allauth
import django
import polib
from django.utils.translation.template import templatize

_PLACEHOLDERS = re.compile(r"(?<!%)%\(([^)]+)\)")
# templatize writes each translatable template string as one of these calls.
_TEMPLATE_CALL = re.compile(r"\b(?:n?p?gettext|_)\(")
_SINGULAR = frozenset({"_", "gettext", "gettext_lazy", "gettext_noop", "ngettext", "ngettext_lazy"})
_CONTEXTUAL = frozenset({"pgettext", "pgettext_lazy", "npgettext", "npgettext_lazy"})

type Msgid = tuple[str | None, str]

CATALOGS = "src/**/locale/*/LC_MESSAGES/*.po"
SORT = "uv run --locked python scripts/translations.py --sort"


def _literal(node: ast.expr) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _calls(tree: ast.AST, unreadable: list[int]) -> Iterator[Msgid]:
    """Marked msgids; a contextual call whose context is not a literal adds its line instead."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        function = node.func
        name = function.id if isinstance(function, ast.Name) else getattr(function, "attr", None)
        arguments = [_literal(argument) for argument in node.args]
        if name in _SINGULAR and arguments and arguments[0] is not None:
            yield None, arguments[0]
        elif name in _CONTEXTUAL and len(arguments) > 1 and arguments[1] is not None:
            if arguments[0] is None:
                unreadable.append(node.lineno)
            else:
                yield arguments[0], arguments[1]


def _template_calls(text: str, unreadable: list[int]) -> Iterator[Msgid]:
    for match in _TEMPLATE_CALL.finditer(text):
        end = match.end()
        while (end := text.find(")", end) + 1) > 0:
            lines: list[int] = []
            try:
                yield from _calls(ast.parse(text[match.start() : end], mode="eval"), lines)
            except SyntaxError:
                continue
            before = text.count("\n", 0, match.start())
            unreadable.extend(before + line for line in lines)
            break


def source_msgids(root: Path) -> tuple[set[Msgid], list[str]]:
    """Every msgid the project's Python sources and templates mark for translation, and each
    place whose context is not a literal. Migrations freeze retired labels and mark nothing."""
    package = root / "src" / "pyracast"
    found: set[Msgid] = set()
    unreadable: list[str] = []
    for path in sorted(package.rglob("*")):
        lines: list[int] = []
        if path.suffix == ".py" and "migrations" not in path.relative_to(package).parts:
            found.update(_calls(ast.parse(path.read_text(encoding="utf-8")), lines))
        elif "templates" in path.parts and path.suffix in {".html", ".txt"}:
            text = templatize(path.read_text(encoding="utf-8"), str(path))
            found.update(_template_calls(text, lines))
        unreadable += [f"{path.relative_to(root).as_posix()}:{line}" for line in lines]
    return found, unreadable


def _entries(sources: Iterable[Path], *, translated: bool = False) -> dict[Msgid, Path]:
    return {
        (entry.msgctxt, entry.msgid): source
        for source in sources
        for entry in polib.pofile(str(source))
        if not entry.obsolete and (entry.translated() or not translated)
    }


def catalog_problems(root: Path) -> list[str]:
    """Msgids no catalogue translates and catalogue msgids no source uses. A project msgid that
    one of Django's or allauth's Turkish catalogues also translates overrides their translation."""
    project = _entries(sorted(root.glob("src/**/locale/tr/LC_MESSAGES/*.po")))
    upstream = _entries(
        (
            source
            for library in (django, allauth)
            for source in sorted(Path(library.__path__[0]).rglob("locale/tr/LC_MESSAGES/*.po"))
        ),
        translated=True,
    )
    used, unreadable = source_msgids(root)
    problems = [f"Unreadable translation context: {place}" for place in unreadable]
    problems += [
        f"Untranslated msgid: {msgid!r}"
        for context, msgid in sorted(used - project.keys() - upstream.keys(), key=repr)
    ]
    problems += [
        f"Orphan msgid: {project[key].relative_to(root).as_posix()}: {key[1]!r}"
        for key in sorted(project.keys() - used - upstream.keys(), key=repr)
    ]
    return problems


def _order(entry: polib.POEntry) -> tuple[str, bool, str]:
    # GNU gettext's --sort-output order: by msgid, then an entry without context first.
    return entry.msgid, entry.msgctxt is not None, entry.msgctxt or ""


def ordered(catalog: polib.POFile) -> str:
    """The catalogue's text with its entries in order, as polib writes them."""
    catalog.sort(key=_order)
    return str(catalog)


def _write(target: Path, text: str) -> None:
    target.write_text(text, encoding="utf-8", newline="\n")


def sort_catalogs(root: Path) -> None:
    for source in sorted(root.glob(CATALOGS)):
        _write(source, ordered(polib.pofile(str(source), check_for_duplicates=True)))


def _side(old: object, ours: object, theirs: object) -> int | None:
    """The version a three-way merge keeps: 1 ours, 2 theirs, None when both changed it."""
    if theirs in (old, ours):
        return 1
    return 2 if ours == old else None


def merge_catalogs(base: Path, ours: Path, theirs: Path) -> int:
    """Git merge driver: merges the three versions entry by entry into `ours`, in order. An
    entry or header both sides changed differently leaves `ours` as it was and fails."""
    sides = [polib.pofile(str(path), check_for_duplicates=True) for path in (base, ours, theirs)]
    entries = [{(entry.msgctxt, entry.msgid): entry for entry in side} for side in sides]
    texts = [{key: str(entry) for key, entry in side.items()} for side in entries]
    catalog = polib.POFile()
    conflicts: list[str] = []
    header = _side(*[(side.header, side.metadata) for side in sides])
    if header is None:
        conflicts.append("the header")
    else:
        catalog.header, catalog.metadata = sides[header].header, sides[header].metadata
    for key in set[Msgid]().union(*entries):
        side = _side(*[version.get(key) for version in texts])
        if side is None:
            conflicts.append(repr(key[1]))
        elif key in entries[side]:
            catalog.append(entries[side][key])
    if conflicts:
        print(f"{ours}: both sides changed {', '.join(sorted(conflicts))}; merge by hand.")
        return 1
    _write(ours, ordered(catalog))
    return 0


def _in_working_directory(path: str) -> Path:
    """`path` with symlinks resolved. Git runs the merge driver from the top of the working tree
    and passes its own temporary files there, so a path anywhere else is refused."""
    directory = os.path.realpath(os.getcwd())
    resolved = os.path.realpath(path)
    if not resolved.startswith(directory + os.sep):
        raise SystemExit(f"{path} is outside the working directory {directory}; refused.")
    return Path(resolved)


def compile_catalogs(root: Path, *, check: bool) -> int:
    for source in sorted(root.glob(CATALOGS)):
        catalog = polib.pofile(str(source), check_for_duplicates=True)
        if catalog.untranslated_entries() or catalog.fuzzy_entries():
            print(f"Incomplete translation catalog: {source}")
            return 1
        for entry in catalog:
            expected = set(_PLACEHOLDERS.findall(entry.msgid + entry.msgid_plural))
            translations = entry.msgstr_plural.values() if entry.msgid_plural else [entry.msgstr]
            if any(set(_PLACEHOLDERS.findall(text)) != expected for text in translations):
                print(f"Translation placeholders differ: {source}: {entry.msgid}")
                return 1
        compiled = catalog.to_binary()
        if check and source.read_text(encoding="utf-8") != ordered(catalog):
            print(f"Unordered translation catalog: {source}; run {SORT}")
            return 1
        if not check:
            source.with_suffix(".mo").write_bytes(compiled)
    if check:
        problems = catalog_problems(root)
        for problem in problems:
            print(problem)
        return 1 if problems else 0
    for target in root.glob("src/**/locale/*/LC_MESSAGES/*.mo"):
        if not target.with_suffix(".po").exists():
            target.unlink()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--sort", action="store_true", help="write the catalogues in order")
    mode.add_argument(
        "--merge",
        nargs=3,
        metavar=("BASE", "OURS", "THEIRS"),
        help="git merge driver; the files must lie inside the directory it runs in",
    )
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    if args.merge:
        return merge_catalogs(*[_in_working_directory(path) for path in args.merge])
    if args.sort:
        sort_catalogs(root)
        return 0
    return compile_catalogs(root, check=args.check)


if __name__ == "__main__":
    raise SystemExit(main())
