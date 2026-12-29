import json
from datetime import date
from pathlib import Path

import pytest

from pyracast.outreach.proof_intake import FIRST_PROOF_NOTICE_DATE

COPY = Path(__file__).resolve().parents[1] / "web/src/features/public-site"


@pytest.mark.parametrize(
    ("language", "purpose"),
    [("tr", "Santral karşılaştırma talebi"), ("en", "Plant comparison request")],  # noqa: RUF001 -- Turkish copy.
)
def test_published_privacy_notice_covers_requests_since_the_first_notice(
    language: str, purpose: str
) -> None:
    privacy = json.loads((COPY / f"legal-copy.{language}.json").read_text(encoding="utf-8"))[
        "privacy"
    ]
    assert date.fromisoformat(privacy["updated"]) >= FIRST_PROOF_NOTICE_DATE
    purposes = next(
        section["table"] for section in privacy["sections"] if section["id"] == "purposes"
    )
    assert any(row[0] == purpose for row in purposes["rows"])
