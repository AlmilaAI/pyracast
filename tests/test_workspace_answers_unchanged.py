import json
from pathlib import Path

import pytest

from tests.support.workspace_screens import client_for, workspace_screens


@pytest.mark.django_db(transaction=True, reset_sequences=True)
def test_administrators_and_viewers_keep_their_workspace_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screens = workspace_screens(monkeypatch)
    expected = json.loads(
        Path(__file__)
        .with_name("support")
        .joinpath("workspace_answers.json")
        .read_text(encoding="utf-8")
    )
    for role, user in (("admin", screens.admin), ("viewer", screens.viewer)):
        client = client_for(user)
        for screen, path in screens.paths().items():
            if role == "viewer" and screen == "trash":
                continue
            response = client.get(path)
            assert response.status_code == (
                403 if role == "viewer" and screen in {"members", "invitations"} else 200
            ), (role, screen)
            assert response.json() == expected[role][screen], (role, screen)


def test_both_workspace_roles_receive_the_forecast_state_and_outage_clock() -> None:
    answers = json.loads(
        Path(__file__)
        .with_name("support")
        .joinpath("workspace_answers.json")
        .read_text(encoding="utf-8")
    )
    for role in ("admin", "viewer"):
        assert "assumed_state" in answers[role]["forecast"]
        assert "forecast_update" in answers[role]["forecast"]
        assert "morning_update" not in answers[role]["outages"]
