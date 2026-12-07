import traceback
from datetime import datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest

from pyracast.forecasts.faults import DamagedStoredDataError, decoding, finite_numbers
from pyracast.incidents.evidence import _capacity, _identifier, _moment, _recorded, _text
from pyracast.plants.forecasting import _source_row, stored_figure


@pytest.mark.parametrize(
    ("value", "error"),
    [
        (True, TypeError),
        ("5", TypeError),
        ([5], TypeError),
        (float("inf"), ValueError),
        (10**400, OverflowError),
        (-1, ValueError),
    ],
    ids=["boolean", "text", "list", "infinite", "beyond-a-float", "negative"],
)
def test_a_stored_available_capacity_that_is_not_a_finite_nonnegative_number_is_refused(
    value: object, error: type[Exception]
) -> None:
    with pytest.raises(error):
        _capacity(value)


def test_a_stored_available_capacity_keeps_a_number_and_a_missing_value() -> None:
    assert (_capacity(None), _capacity(2), _capacity(1.5), _capacity(0)) == (None, 2, 1.5, 0)


@pytest.mark.parametrize("value", [True, "5", 5.0], ids=["boolean", "text", "float"])
def test_a_stored_identifier_that_is_not_an_integer_is_refused(value: object) -> None:
    with pytest.raises(TypeError):
        _identifier(value)


def test_a_stored_integer_identifier_is_kept() -> None:
    assert _identifier(5) == 5


@pytest.mark.parametrize(
    ("value", "error"),
    [(False, TypeError), (0, TypeError), ("", ValueError), ("2026-11-09T09:15:00", ValueError)],
    ids=["false", "number", "empty", "naive"],
)
def test_a_stored_instant_that_is_not_aware_text_is_refused(
    value: object, error: type[Exception]
) -> None:
    with pytest.raises(error):
        _moment(value)


def test_a_stored_incident_revision_that_is_not_an_object_is_refused() -> None:
    with pytest.raises(TypeError):
        _recorded(cast(Any, SimpleNamespace(snapshot=[1])))


def test_a_source_interval_that_is_not_an_object_is_refused() -> None:
    with pytest.raises(TypeError):
        _source_row(None)


@pytest.mark.parametrize("value", [None, 5, [1], True])
def test_a_stored_text_field_that_is_not_text_is_refused(value: object) -> None:
    with pytest.raises(TypeError):
        _text(value)


@pytest.mark.parametrize(
    "row", [{"start": 1, "end": "x"}, {"start": "x", "end": None}, {"start": "x"}]
)
def test_a_source_interval_without_text_bounds_is_refused(row: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="timestamps"):
        _source_row(row)


@pytest.mark.parametrize("value", [True, "5", [5]])
def test_a_stored_figure_that_is_not_a_number_is_refused(value: object) -> None:
    with pytest.raises(TypeError):
        stored_figure(value)


@pytest.mark.parametrize("value", [float("inf"), {"a": [1, float("inf")]}, [{"b": float("nan")}]])
def test_a_stored_document_with_an_infinite_number_is_refused(value: object) -> None:
    with pytest.raises(ValueError, match="not finite"):
        finite_numbers(value)


@pytest.mark.parametrize("value", [float("inf"), float("nan")])
def test_a_stored_figure_that_is_not_finite_is_refused(value: float) -> None:
    with pytest.raises(ValueError, match="not finite"):
        stored_figure(value)


def test_a_damage_traceback_does_not_quote_the_stored_value() -> None:
    with pytest.raises(DamagedStoredDataError) as damage, decoding("incident_revision", 7):
        datetime.fromisoformat("09.11.2026 09:15")
    formatted = "".join(traceback.format_exception(damage.value))
    assert "incident_revision" in formatted
    assert "09.11.2026" not in formatted
