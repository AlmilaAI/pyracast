import subprocess
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import polib
import pytest
import yaml
from django.template.loader import get_template
from django.utils import translation

from pyracast.languages import browser_language
from pyracast.platform_admin.forms import ProviderSetupForm
from scripts.translations import (
    catalog_problems,
    compile_catalogs,
    merge_catalogs,
    sort_catalogs,
)
from tests.support.isolated_git import git

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/translations.py"


def ci_jobs() -> dict[str, dict[str, Any]]:
    jobs: dict[str, dict[str, Any]] = yaml.safe_load(
        (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    )["jobs"]
    return jobs


def test_packaged_catalogs_are_complete_and_compiled() -> None:
    exit_code = compile_catalogs(ROOT, check=True)
    assert exit_code == 0
    templates = ROOT / "src/pyracast/regions/templates"
    for template in templates.rglob("*.html"):
        get_template(template.relative_to(templates).as_posix())


def test_every_catalog_ends_with_exactly_one_newline() -> None:
    sources = sorted(ROOT.glob("src/**/locale/*/LC_MESSAGES/*.po"))

    assert sources
    assert [
        source.relative_to(ROOT).as_posix()
        for source in sources
        if not source.read_bytes().endswith(b'"\n')
    ] == []


def test_every_turkish_catalog_translates_in_the_test_run() -> None:
    sources = sorted(ROOT.glob("src/**/locale/tr/LC_MESSAGES/django.po"))

    assert sources
    with translation.override("tr"):
        for source in sources:
            entry = polib.pofile(str(source))[0]
            if entry.msgid_plural:
                for count, original in ((1, entry.msgid), (2, entry.msgid_plural)):
                    expected = entry.msgstr_plural[count - 1]
                    assert expected, source
                    assert expected != original, source
                    assert (
                        translation.ngettext(entry.msgid, entry.msgid_plural, count) == expected
                    ), source
            else:
                assert entry.msgstr != entry.msgid, source
                assert translation.gettext(entry.msgid) == entry.msgstr, source


def dockerfile_stages(path: Path) -> list[list[str]]:
    stages: list[list[str]] = []
    for line in path.read_text(encoding="utf-8").replace("\\\n", " ").splitlines():
        instruction = " ".join(line.split())
        if instruction.upper().startswith("FROM "):
            stages.append([])
        if stages and instruction and not instruction.startswith("#"):
            stages[-1].append(instruction)
    return stages


def image_dockerfiles() -> list[Path]:
    builds = [
        step["with"]
        for step in ci_jobs()["deployment"]["steps"]
        if step.get("uses", "").startswith("docker/build-push-action@")
    ]
    assert builds
    return [ROOT / build.get("file", f"{build['context']}/Dockerfile") for build in builds]


def test_every_django_image_compiles_the_catalogs_before_installing_the_project() -> None:
    builds = []
    for dockerfile in image_dockerfiles():
        for stage in dockerfile_stages(dockerfile):
            installs = [
                index
                for index, instruction in enumerate(stage)
                if "uv sync" in instruction and "--no-install-project" not in instruction
            ]
            if installs:
                builds.append((dockerfile, stage, installs[0]))

    assert [dockerfile.relative_to(ROOT).as_posix() for dockerfile, *_ in builds] == ["Dockerfile"]
    for dockerfile, stage, install in builds:
        compiles = [
            index
            for index, instruction in enumerate(stage)
            if instruction.endswith("python -m django compilemessages")
        ]
        assert compiles, dockerfile
        assert stage.index("COPY src ./src") < compiles[0] < install, dockerfile
        assert any(
            "apt-get install" in instruction and " gettext" in instruction
            for instruction in stage[: compiles[0]]
        ), dockerfile


def test_compiled_catalogs_never_come_from_the_source_tree() -> None:
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    image_context = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()

    assert "*.mo" in ignored
    assert image_context.index("**/*.mo") > image_context.index("!src/**")


def test_every_ci_job_that_runs_pytest_directly_compiles_the_catalogs_first() -> None:
    checked = []
    for name, job in ci_jobs().items():
        commands = [step.get("run", "") for step in job["steps"]]
        for index, command in enumerate(commands):
            if " -m pytest" in command:
                checked.append(name)
                assert any(
                    earlier.endswith("python scripts/translations.py")
                    for earlier in commands[:index]
                ), name

    assert checked


def test_oversized_browser_header_cannot_truncate_a_zero_quality() -> None:
    assert browser_language(" " * 8190 + "tr;q=0") == (None, frozenset({"*"}))


def test_admin_date_control_preserves_html_date_format_in_turkish() -> None:
    with translation.override("tr"):
        widget = ProviderSetupForm.base_fields["installation_date"].widget
        assert 'value="2020-01-01"' in widget.render("installation_date", date(2020, 1, 1))


def marked(root: Path, python: str = "", template: str = "") -> None:
    package = root / "src/pyracast"
    (package / "templates").mkdir(parents=True)
    (package / "example.py").write_text(
        "from django.utils.translation import gettext as _\n" + python, encoding="utf-8"
    )
    (package / "templates/example.html").write_text("{% load i18n %}" + template, encoding="utf-8")


def catalogued(root: Path, *entries: tuple[str, str]) -> None:
    source = root / "src/example/locale/tr/LC_MESSAGES/django.po"
    source.parent.mkdir(parents=True)
    catalog = polib.POFile()
    for msgid, msgstr in entries:
        catalog.append(polib.POEntry(msgid=msgid, msgstr=msgstr))
    catalog.save(str(source))


def test_the_project_catalogs_translate_exactly_the_marked_texts() -> None:
    assert catalog_problems(ROOT) == []


def test_the_check_refuses_a_catalogued_text_no_source_marks(tmp_path: Path) -> None:
    marked(tmp_path, '_("Saved")\n')
    catalogued(tmp_path, ("Saved", "Kaydedildi"), ("Reworded", "Değişti"))

    assert catalog_problems(tmp_path) == [
        "Orphan msgid: src/example/locale/tr/LC_MESSAGES/django.po: 'Reworded'"
    ]
    exit_code = compile_catalogs(tmp_path, check=True)
    assert exit_code == 1


def test_the_check_refuses_a_marked_text_no_catalog_translates(tmp_path: Path) -> None:
    marked(
        tmp_path,
        'LABEL = _("Saved")\n',
        '{% translate "Queued" %}{% blocktranslate %}For {{ plant }}{% endblocktranslate %}',
    )
    catalogued(tmp_path, ("Saved", "Kaydedildi"))

    assert catalog_problems(tmp_path) == [
        "Untranslated msgid: 'For %(plant)s'",
        "Untranslated msgid: 'Queued'",
    ]


def test_marks_without_a_call_and_django_catalog_overrides_count_as_used(tmp_path: Path) -> None:
    marked(
        tmp_path,
        "from django.utils.translation import gettext_noop, pgettext_lazy\n"
        'STATE = gettext_noop("Needs validation")\n'
        'KIND = pgettext_lazy("console", "Remove")\n',
        '{{ value|default:_("No reason given") }}',
    )
    catalogued(
        tmp_path,
        ("Needs validation", "Doğrulama gerekiyor"),
        ("No reason given", "Gerekçe verilmedi"),
        ("Error", "Hata"),
    )
    source = tmp_path / "src/example/locale/tr/LC_MESSAGES/django.po"
    catalog = polib.pofile(str(source))
    catalog.append(polib.POEntry(msgctxt="console", msgid="Remove", msgstr="Sil"))
    catalog.save(str(source))

    assert catalog_problems(tmp_path) == []


def test_a_text_marked_only_in_a_migration_keeps_no_catalog_entry(tmp_path: Path) -> None:
    marked(tmp_path, '_("Saved")\n')
    migration = tmp_path / "src/pyracast/example/migrations/0001_initial.py"
    migration.parent.mkdir(parents=True)
    migration.write_text(
        'from django.utils.translation import gettext_lazy\nLABEL = gettext_lazy("Retired")\n',
        encoding="utf-8",
    )
    catalogued(tmp_path, ("Saved", "Kaydedildi"), ("Retired", "Emekli"))

    assert catalog_problems(tmp_path) == [
        "Orphan msgid: src/example/locale/tr/LC_MESSAGES/django.po: 'Retired'"
    ]


def test_a_library_catalog_excuses_only_the_texts_it_translates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marked(tmp_path, '_("Close the fixture")\n_("Retry the fixture")\n')
    catalogued(tmp_path, ("Fixture draft", "Taslak"))
    library = tmp_path / "library"
    upstream = library / "locale/tr/LC_MESSAGES/django.po"
    upstream.parent.mkdir(parents=True)
    catalog = polib.POFile()
    for msgid, msgstr in (
        ("Close the fixture", "Kapat"),
        ("Retry the fixture", ""),
        ("Fixture draft", ""),
    ):
        catalog.append(polib.POEntry(msgid=msgid, msgstr=msgstr))
    catalog.save(str(upstream))
    monkeypatch.setattr("scripts.translations.allauth", SimpleNamespace(__path__=[str(library)]))

    assert catalog_problems(tmp_path) == [
        "Untranslated msgid: 'Retry the fixture'",
        "Orphan msgid: src/example/locale/tr/LC_MESSAGES/django.po: 'Fixture draft'",
    ]


def test_a_contextual_text_whose_context_is_not_a_literal_is_reported(tmp_path: Path) -> None:
    marked(
        tmp_path,
        "from django.utils.translation import pgettext_lazy\n"
        'CONTEXT = "console"\n'
        'KIND = pgettext_lazy(CONTEXT, "Remove")\n',
        '{% translate "Queued" context "console" %}',
    )
    catalogued(tmp_path)
    source = tmp_path / "src/example/locale/tr/LC_MESSAGES/django.po"
    catalog = polib.pofile(str(source))
    catalog.append(polib.POEntry(msgctxt="console", msgid="Queued", msgstr="Sirada"))
    catalog.save(str(source))

    assert catalog_problems(tmp_path) == [
        "Unreadable translation context: src/pyracast/example.py:4"
    ]


def test_catalog_check_validates_sources_without_writing_and_compile_writes_them(
    tmp_path: Path,
) -> None:
    marked(tmp_path, '_("Saved")\n')
    source = tmp_path / "src/example/locale/tr/LC_MESSAGES/django.po"
    source.parent.mkdir(parents=True)
    compiled = source.with_suffix(".mo")
    catalog = polib.POFile()
    catalog.metadata = {"Language": "tr", "Content-Type": "text/plain; charset=UTF-8"}
    catalog.append(polib.POEntry(msgid="Saved", msgstr="Kaydedildi"))
    catalog.save(str(source))
    exit_code = compile_catalogs(tmp_path, check=True)
    assert exit_code == 0
    assert not compiled.exists()
    exit_code = compile_catalogs(tmp_path, check=False)
    assert exit_code == 0
    assert [(entry.msgid, entry.msgstr) for entry in polib.mofile(str(compiled))] == [
        ("Saved", "Kaydedildi")
    ]
    first = compiled.read_bytes()
    exit_code = compile_catalogs(tmp_path, check=False)
    assert exit_code == 0
    assert compiled.read_bytes() == first
    catalog.append(polib.POEntry(msgid="Unknown", msgstr=""))
    catalog.save(str(source))
    exit_code = compile_catalogs(tmp_path, check=True)
    assert exit_code == 1
    exit_code = compile_catalogs(tmp_path, check=False)
    assert exit_code == 1


@pytest.mark.parametrize("rename", [False, True])
def test_compilation_removes_generated_catalogs_without_a_source(
    tmp_path: Path, rename: bool
) -> None:
    marked(tmp_path, '_("Saved")\n' if rename else "")
    source = tmp_path / "src/example/locale/tr/LC_MESSAGES/django.po"
    source.parent.mkdir(parents=True)
    catalog = polib.POFile()
    catalog.append(polib.POEntry(msgid="Saved", msgstr="Kaydedildi"))
    catalog.save(str(source))
    exit_code = compile_catalogs(tmp_path, check=False)
    assert exit_code == 0
    compiled = source.with_suffix(".mo")
    assert compiled.exists()
    renamed = source.with_name("messages.po")
    if rename:
        source.rename(renamed)
    else:
        source.unlink()

    exit_code = compile_catalogs(tmp_path, check=True)
    assert exit_code == 0
    assert compiled.exists()
    assert not renamed.with_suffix(".mo").exists()
    exit_code = compile_catalogs(tmp_path, check=False)
    assert exit_code == 0
    assert not compiled.exists()
    if rename:
        assert [
            (entry.msgid, entry.msgstr) for entry in polib.mofile(str(renamed.with_suffix(".mo")))
        ] == [("Saved", "Kaydedildi")]


@pytest.mark.parametrize("flags", [["fuzzy"], []])
def test_untranslated_or_fuzzy_catalog_cannot_replace_artifact(
    tmp_path: Path, flags: list[str]
) -> None:
    source = tmp_path / "src/example/locale/tr/LC_MESSAGES/django.po"
    source.parent.mkdir(parents=True)
    catalog = polib.POFile()
    catalog.append(polib.POEntry(msgid="Saved", msgstr="Kaydedildi" if flags else "", flags=flags))
    catalog.save(str(source))
    exit_code = compile_catalogs(tmp_path, check=False)
    assert exit_code == 1
    assert not source.with_suffix(".mo").exists()


def test_catalog_compilation_rejects_changed_interpolation_parameters(tmp_path: Path) -> None:
    source = tmp_path / "src/example/locale/tr/LC_MESSAGES/django.po"
    source.parent.mkdir(parents=True)
    catalog = polib.POFile()
    catalog.append(polib.POEntry(msgid="Forecast for %(plant)s", msgstr="%(user)s tahmini"))
    catalog.save(str(source))
    exit_code = compile_catalogs(tmp_path, check=False)
    assert exit_code == 1
    assert not source.with_suffix(".mo").exists()
    catalog[0].msgstr = "%(plant)s tahmini"
    catalog.save(str(source))
    exit_code = compile_catalogs(tmp_path, check=False)
    assert exit_code == 0


def written(path: Path, *entries: tuple[str | None, str, str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    catalog = polib.POFile()
    catalog.metadata = {"Language": "tr", "Content-Type": "text/plain; charset=UTF-8"}
    for msgctxt, msgid, msgstr in entries:
        catalog.append(polib.POEntry(msgctxt=msgctxt, msgid=msgid, msgstr=msgstr))
    path.write_text(str(catalog), encoding="utf-8", newline="\n")
    return path


def keys(path: Path) -> list[tuple[str | None, str, str]]:
    return [(entry.msgctxt, entry.msgid, entry.msgstr) for entry in polib.pofile(str(path))]


def test_the_check_refuses_an_unordered_catalog_and_sorting_orders_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    marked(tmp_path, '_("Saved")\n_("Queued")\npgettext("console", "Saved")\n')
    source = written(
        tmp_path / "src/example/locale/tr/LC_MESSAGES/django.po",
        ("console", "Saved", "Kayitli"),
        (None, "Saved", "Kaydedildi"),
        (None, "Queued", "Sirada"),
    )

    exit_code = compile_catalogs(tmp_path, check=True)
    assert exit_code == 1
    captured = capsys.readouterr()
    assert "Unordered translation catalog:" in captured.out
    sort_catalogs(tmp_path)
    assert keys(source) == [
        (None, "Queued", "Sirada"),
        (None, "Saved", "Kaydedildi"),
        ("console", "Saved", "Kayitli"),
    ]
    exit_code = compile_catalogs(tmp_path, check=True)
    assert exit_code == 0
    text = source.read_bytes()
    sort_catalogs(tmp_path)
    assert source.read_bytes() == text


def test_the_merge_driver_keeps_both_sides_entries_in_order(tmp_path: Path) -> None:
    base = written(tmp_path / "base.po", (None, "B", "b"), (None, "A", "a"), (None, "C", "c"))
    ours = written(tmp_path / "ours.po", (None, "A", "a"), (None, "B", "b"), (None, "D", "d"))
    theirs = written(tmp_path / "theirs.po", (None, "B", "b2"), (None, "A", "a"), (None, "E", "e"))

    exit_code = merge_catalogs(base, ours, theirs)
    assert exit_code == 0
    assert keys(ours) == [(None, "A", "a"), (None, "B", "b2"), (None, "D", "d"), (None, "E", "e")]
    assert polib.pofile(str(ours)).metadata["Language"] == "tr"


def test_the_merge_driver_refuses_an_entry_both_sides_changed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = written(tmp_path / "base.po", (None, "A", "a"))
    ours = written(tmp_path / "ours.po", (None, "A", "a1"), (None, "B", "b"))
    theirs = written(tmp_path / "theirs.po", (None, "A", "a2"))
    before = ours.read_bytes()

    exit_code = merge_catalogs(base, ours, theirs)
    assert exit_code == 1
    assert ours.read_bytes() == before
    captured = capsys.readouterr()
    assert "both sides changed 'A'" in captured.out


def test_git_merges_the_catalogs_with_the_merge_driver() -> None:
    attributes = (ROOT / ".gitattributes").read_text(encoding="utf-8").splitlines()
    page = (ROOT / "docs/flows/i18n-and-language.md").read_text(encoding="utf-8")

    assert "*.po merge=translations" in attributes
    assert (
        'git -c merge.translations.driver="uv run --locked python scripts/translations.py'
        ' --merge %O %A %B" rebase origin/main'
    ) in page


def merge_driver(directory: Path, *paths: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 -- The project's interpreter runs the project's script.
        [sys.executable, str(SCRIPT), "--merge", *map(str, paths)],
        cwd=directory,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


@pytest.mark.parametrize("escape", ["outside", "through-parent"])
def test_the_merge_driver_refuses_a_file_outside_its_working_directory(
    tmp_path: Path, escape: str
) -> None:
    tree = tmp_path / "tree"
    base = written(tree / "base.po", (None, "A", "a"))
    theirs = written(tree / "theirs.po", (None, "A", "a"), (None, "B", "b"))
    # Starts with the tree's own path, so only a separator-terminated prefix check refuses it.
    outside = written(tmp_path / "tree.po", (None, "A", "a"))
    before = outside.read_bytes()
    ours = outside if escape == "outside" else tree / ".." / outside.name

    result = merge_driver(tree, base, ours, theirs)

    assert result.returncode != 0
    assert outside.read_bytes() == before
    assert "outside the working directory" in result.stderr


def test_git_runs_the_merge_driver_on_its_own_temporary_files(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    catalog = written(repository / "locale/django.po", (None, "A", "a"))
    (repository / ".gitattributes").write_text(
        "*.po merge=translations\n", encoding="utf-8", newline="\n"
    )
    git(repository, "init", "--quiet")
    git(repository, "add", "--all")
    git(repository, "commit", "--quiet", "--message", "base")
    git(repository, "checkout", "--quiet", "-b", "theirs")
    written(catalog, (None, "A", "a"), (None, "C", "c"))
    git(repository, "commit", "--quiet", "--all", "--message", "theirs")
    git(repository, "checkout", "--quiet", "-")
    written(catalog, (None, "A", "a"), (None, "B", "b"))
    git(repository, "commit", "--quiet", "--all", "--message", "ours")
    driver = f'"{Path(sys.executable).as_posix()}" "{SCRIPT.as_posix()}" --merge %O %A %B'

    git(repository, "-c", f"merge.translations.driver={driver}", "merge", "--no-edit", "theirs")

    assert keys(catalog) == [(None, "A", "a"), (None, "B", "b"), (None, "C", "c")]
