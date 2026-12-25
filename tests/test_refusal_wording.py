from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from django.core.exceptions import ValidationError
from django.utils import translation
from rest_framework import serializers

from pyracast.api.serializers import InputSerializer
from pyracast.errors import DomainError
from pyracast.plants.operations import EDIT_BLOCK_MESSAGES, PlantEditBlock
from pyracast.plants.production_changes import ObservationInput, normalize_observation
from pyracast.regions.operations import require_name, validate_location

NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)
GENERIC = {"en": "Something went wrong. Try again.", "tr": "Bir sorun oluştu. Tekrar deneyin."}


class NamedInput(InputSerializer):
    name = serializers.CharField()


def refusal(call: Callable[[], object], language: str) -> dict[str, list[str]]:
    with translation.override(language):
        with pytest.raises(ValidationError) as raised:
            call()
        error = raised.value
        if isinstance(error, DomainError) and error.field:
            return {error.field: error.messages}
        return {"": error.messages}


def unzoned_production() -> None:
    start = datetime(2026, 5, 1, 10)
    observation = ObservationInput(
        start, start + timedelta(hours=1), Decimal("1.0"), "valid", "operator"
    )
    normalize_observation(observation, "MWh", ZoneInfo("Europe/Istanbul"), NOW)


@pytest.mark.parametrize("language", ["en", "tr"])
@pytest.mark.parametrize("guard", [unzoned_production])
def test_input_only_a_broken_client_sends_answers_the_generic_sentence(
    guard: Callable[[], None], language: str
) -> None:
    assert refusal(guard, language) == {"": [GENERIC[language]]}


@pytest.mark.parametrize("language", ["en", "tr"])
def test_an_unknown_field_answers_the_generic_sentence(language: str) -> None:
    serializer = NamedInput(data={"name": "Plant", "colour": "red"})
    with translation.override(language):
        assert not serializer.is_valid()
        assert serializer.errors == {"non_field_errors": [GENERIC[language]]}


@pytest.mark.parametrize(
    ("language", "text"),
    [
        ("en", "The plant name contains an invisible character. Type the name again."),
        ("tr", "Santral ad\u0131nda görünmeyen bir karakter var. Ad\u0131 yeniden yaz\u0131n."),
    ],
)
def test_a_plant_name_with_an_invisible_character_asks_to_type_it_again(
    language: str, text: str
) -> None:
    assert refusal(lambda: require_name("Solar\x00 One"), language) == {"name": [text]}


@pytest.mark.parametrize(
    ("language", "text"),
    [
        ("en", "Forecasts are not yet available for plants at this location."),
        ("tr", "Bu konumdaki santraller için henüz tahmin yap\u0131lm\u0131yor."),
    ],
)
def test_an_unsupported_location_explains_forecast_availability(language: str, text: str) -> None:
    assert refusal(lambda: validate_location(52.52, 13.405), language) == {"latitude": [text]}


@pytest.mark.parametrize(
    ("language", "suspended"),
    [
        (
            "en",
            "Pyracast suspended this plant, so its technical details cannot be changed.",
        ),
        (
            "tr",
            "Pyracast bu santrali ask\u0131ya ald\u0131; bu nedenle teknik bilgileri "
            "değiştirilemez.",
        ),
    ],
)
def test_a_blocked_technical_details_edit_says_why_it_is_blocked(
    language: str, suspended: str
) -> None:
    with translation.override(language):
        assert str(EDIT_BLOCK_MESSAGES[PlantEditBlock.SUSPENDED]) == suspended
# Run once beside this change.
