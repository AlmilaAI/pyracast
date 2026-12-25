import json
from pathlib import Path

import pytest

from scripts import generate_example_mail


def test_the_front_page_shows_the_forecast_email_of_today() -> None:
    stored = generate_example_mail.OUTPUT.read_text(encoding="utf-8")
    assert stored == generate_example_mail.generate(), (
        f"The forecast email changed. Run: {generate_example_mail.COMMAND}"
    )


@pytest.mark.parametrize("language", ["en", "tr"])
def test_the_shown_email_has_no_link_and_no_heading_of_its_own(language: str) -> None:
    html = generate_example_mail.example_mail(language)["html"]
    assert html.startswith("<table")
    assert "href=" not in html
    assert "<h1" not in html
    assert generate_example_mail.NAMES[language][0] in html


def test_the_command_writes_the_email_in_both_languages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "mail.json"
    monkeypatch.setattr(generate_example_mail, "OUTPUT", output)
    assert generate_example_mail.main() == 0
    assert set(json.loads(output.read_text(encoding="utf-8"))) == {"en", "tr"}


def test_a_template_without_its_card_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "pyracast.notifications.rendering.render_forecast",
        lambda **_: {"subject": "", "attachment_name": "", "html": "<p>bare</p>"},
    )
    with pytest.raises(ValueError, match="no card"):
        generate_example_mail.example_mail("en")
# Run once beside this change.
