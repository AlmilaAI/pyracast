from decimal import Decimal
from typing import Any, cast

import pytest
from rest_framework import serializers

from pyracast.api.serializers import FiniteDecimal
from pyracast.energy import (
    ENERGY_MAX_MWH,
    ENERGY_QUANTUM_MWH,
    ZERO_ENERGY_MWH,
    interval_energy_to_mwh,
    quantize_energy_mwh,
    quantize_interval_energy_mwh,
)


def test_interval_energy_to_mwh_converts_all_units_and_preserves_long_decimals() -> None:
    assert interval_energy_to_mwh(Decimal(4000), "kW", 15) == Decimal(1)
    assert interval_energy_to_mwh(Decimal("1.23456"), "MW", 30) == Decimal("0.61728")
    assert interval_energy_to_mwh(Decimal("1234.56"), "kWh", 60) == Decimal("1.23456")
    assert interval_energy_to_mwh(Decimal("2.5"), "MWh", 60) == Decimal("2.5")
    zero = interval_energy_to_mwh(Decimal("-0.0"), "kWh", 60)
    assert zero == Decimal(0)
    assert not zero.is_signed()

    long_value = Decimal("1." + "0" * 35 + "1")
    assert interval_energy_to_mwh(long_value, "kWh", 60) == Decimal("0.001" + "0" * 35 + "1")
    assert interval_energy_to_mwh(long_value, "kW", 15) == Decimal("0.00025" + "0" * 34 + "25")


def test_interval_energy_to_mwh_refuses_invalid_inputs_and_extreme_exponents() -> None:
    for bad_value in (cast(Any, 1.5), Decimal("NaN"), Decimal("Infinity")):
        with pytest.raises(ValueError, match="finite Decimal"):
            interval_energy_to_mwh(bad_value, "MWh", 60)
    with pytest.raises(ValueError, match="Unsupported energy unit"):
        interval_energy_to_mwh(Decimal(1), cast(Any, "Wh"), 60)
    with pytest.raises(ValueError, match="Unsupported interval length"):
        interval_energy_to_mwh(Decimal(1), "kW", 20)
    with pytest.raises(ValueError, match="out of decimal range"):
        interval_energy_to_mwh(Decimal("1E-1000000000000000025"), "kWh", 60)


def test_quantize_energy_mwh_rounds_half_away_from_zero_and_enforces_bounds() -> None:
    assert Decimal("0.000001") == ENERGY_QUANTUM_MWH
    assert Decimal("1000000000") == ENERGY_MAX_MWH
    assert quantize_energy_mwh(Decimal("0")) == ZERO_ENERGY_MWH
    neg_zero = quantize_energy_mwh(Decimal("-0.0"))
    assert neg_zero == ZERO_ENERGY_MWH
    assert not neg_zero.is_signed()
    assert quantize_energy_mwh(Decimal("0.0000004")) == ZERO_ENERGY_MWH
    assert quantize_energy_mwh(Decimal("0.0000005")) == Decimal("0.000001")
    assert quantize_energy_mwh(Decimal("0.0000015")) == Decimal("0.000002")
    assert quantize_energy_mwh(Decimal("0.0317925")) == Decimal("0.031793")
    assert quantize_energy_mwh(Decimal("1e-1000000")) == ZERO_ENERGY_MWH
    assert quantize_energy_mwh(Decimal("999999999.9999994")) == Decimal("999999999.999999")
    tiny_neg = quantize_energy_mwh(Decimal("-0.0000004"), allow_negative=True)
    assert tiny_neg == ZERO_ENERGY_MWH
    assert not tiny_neg.is_signed()
    assert quantize_energy_mwh(Decimal("-0.0000005"), allow_negative=True) == Decimal("-0.000001")

    for bad in (cast(Any, 1.0), Decimal("NaN"), Decimal("Infinity")):
        with pytest.raises(ValueError, match="finite Decimal"):
            quantize_energy_mwh(bad)
    with pytest.raises(ValueError, match="non-negative"):
        quantize_energy_mwh(Decimal("-0.000001"))
    for overflow in (
        Decimal("1000000000"),
        Decimal("999999999.9999995"),
        Decimal("1e26"),
        Decimal("1e1000000"),
    ):
        with pytest.raises(ValueError, match="storage range"):
            quantize_energy_mwh(overflow)
    with pytest.raises(ValueError, match="storage range"):
        quantize_energy_mwh(Decimal("-1e1000000"), allow_negative=True)
    with pytest.raises(ValueError, match="storage range"):
        quantize_interval_energy_mwh(Decimal("1e1000000"), "kWh")


def test_quantize_interval_energy_mwh_composes_conversion_and_rounding() -> None:
    assert quantize_interval_energy_mwh(Decimal("127.17"), "kW", 15) == Decimal("0.031793")
    assert quantize_interval_energy_mwh(
        Decimal("-0.006"), "kW", 15, allow_negative=True
    ) == Decimal("-0.000002")


def test_finite_decimal_serializer_field_parses_exact_decimals_and_rejects_invalid() -> None:
    field = FiniteDecimal(min_value=0)
    assert field.run_validation("1.000000000000000000000000000000000001") == Decimal(
        "1.000000000000000000000000000000000001"
    )
    assert field.run_validation(12.5) == Decimal("12.5")
    for bad in (True, False, float("nan"), float("inf"), "NaN", "Infinity", -1):
        with pytest.raises(serializers.ValidationError):
            field.run_validation(bad)
