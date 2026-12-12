import inspect
import json
from pathlib import Path
from typing import NotRequired, TypedDict

import pytest
from django.utils import translation

from pyracast import eic
from pyracast.eic import AcceptedEic, EicCheck, EicRefusal, RefusedEic, check_eic, check_eic_format
from pyracast.metering.plant_codes import EIC_REFUSALS

ROOT = Path(__file__).resolve().parents[1]
PUBLISHED = frozenset(
    {
        "11XRWENET12345-2",
        "11Y123456789012T",
        "10X1001A1001A450",
        "10YCB-TURKEY---V",
        "10XTR-TEIAS----9",
        "40X000000000002P",
        "40V000000000001I",
        "50WP00000000493N",
        "10T-1001-10010AS",
        "10Z-1001-10010AI",
        "11A0-0000-0001-W",
        "11W0-0000-0004-B",
        "22XWATTPLUS----G",
        "10YTR-TEIAS----W",
        "10X1001A1001A56W",
    }
)
WITHOUT_A_CHECK_CHARACTER = frozenset({"10T1001C--001410", "40W0000000000120"})
ENTRY_HAZARDS = (" ", "\u00a0", "\u200b", "\ufeff", "\t", "\n", "w", "\u0131", "\u0130", "\uff14")
STANDARD_TERMS = ("LIO", "check character", "Mod 37", "object type")


class EicCase(TypedDict):
    entered: str
    result: str
    code: NotRequired[str]
    outsideMarket: NotRequired[bool]
    why: str


def eic_cases() -> list[EicCase]:
    path = ROOT / "web/tests/support/eic-cases.json"
    cases: list[EicCase] = json.loads(path.read_text(encoding="utf-8"))
    return cases


def expected(case: EicCase) -> EicCheck:
    if case["result"] == "accepted":
        return AcceptedEic(case["code"])
    return RefusedEic(EicRefusal(case["result"]))


def web_texts(language: str) -> dict[str, str]:
    path = ROOT / "web/messages" / language / "workspace.json"
    texts: dict[str, str] = json.loads(path.read_text(encoding="utf-8"))["PlantConfiguration"]
    return texts


@pytest.mark.parametrize("case", eic_cases(), ids=lambda case: case["why"])
def test_a_plant_code_is_judged_by_its_characters_length_shape_and_last_character(
    case: EicCase,
) -> None:
    assert check_eic(case["entered"]) == expected(case)


@pytest.mark.parametrize("case", eic_cases(), ids=lambda case: case["why"])
def test_the_format_alone_refuses_only_characters_and_length(case: EicCase) -> None:
    result = check_eic_format(case["entered"])

    if case["result"] in (EicRefusal.CHARACTERS, EicRefusal.LENGTH):
        assert result == expected(case)
    else:
        assert result == AcceptedEic(case.get("code", case["entered"]))


def test_the_shared_cases_hold_every_reason_published_code_and_entry_hazard() -> None:
    cases = eic_cases()
    accepted = {case["code"] for case in cases if case["result"] == "accepted"}
    mistyped = {case["entered"] for case in cases if case["result"] == EicRefusal.MISTYPED}
    entered = "".join(case["entered"] for case in cases)

    assert {case["result"] for case in cases} == {"accepted", *EicRefusal}
    assert accepted >= PUBLISHED
    assert mistyped >= WITHOUT_A_CHECK_CHARACTER
    assert [hazard for hazard in ENTRY_HAZARDS if hazard not in entered] == []
    assert {case["outsideMarket"] for case in cases if case["result"] == "accepted"} == {
        True,
        False,
    }


def test_no_public_function_tells_the_last_character_of_a_prefix() -> None:
    prefix = "40W000000000001"
    functions = {
        name: value
        for name, value in vars(eic).items()
        if inspect.isfunction(value) and value.__module__ == eic.__name__ and name[0] != "_"
    }

    assert {name: function(prefix) for name, function in functions.items()} == {
        "is_eic": False,
        "normalize_eic": prefix,
        "check_eic_format": RefusedEic(EicRefusal.LENGTH),
        "check_eic": RefusedEic(EicRefusal.LENGTH),
    }


@pytest.mark.parametrize("language", ["en", "tr"])
def test_the_field_and_the_server_refuse_a_code_with_the_same_sentence(language: str) -> None:
    web = web_texts(language)
    with translation.override(language):
        server = {reason: str(text) for reason, text in EIC_REFUSALS.items()}

    assert (web["eicLength"], web["eicCharacters"]) == (
        server[EicRefusal.LENGTH],
        server[EicRefusal.CHARACTERS],
    )
    assert server[EicRefusal.SHAPE] == server[EicRefusal.MISTYPED]
    assert web["eicMistyped"].startswith(server[EicRefusal.MISTYPED])
    assert "{contact}" in web["eicMistyped"]


@pytest.mark.parametrize("language", ["en", "tr"])
def test_no_plant_code_text_uses_a_term_of_the_standard(language: str) -> None:
    web = web_texts(language)
    texts = [web[key] for key in web if key.startswith("eic")]
    with translation.override(language):
        texts += [str(text) for text in EIC_REFUSALS.values()]

    assert [text for text in texts for term in STANDARD_TERMS if term.lower() in text.lower()] == []
