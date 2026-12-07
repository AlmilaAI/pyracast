from decimal import Decimal

from pyracast.plants.plan_financial_scenario import (
    PlanScenarioHour,
    plan_financial_scenario,
    scenario_hour_cost,
)


def test_cost_uses_the_direction_and_rate_for_each_hour() -> None:
    result = plan_financial_scenario(
        [
            PlanScenarioHour(
                Decimal("10"),
                Decimal("12"),
                Decimal("9"),
                Decimal("100.50"),
                Decimal("20"),
                "TRY",
            ),
            PlanScenarioHour(
                Decimal("10"), Decimal("6"), Decimal("12"), Decimal("50"), Decimal("-10"), "TRY"
            ),
        ]
    )

    assert result == {
        "status": "available",
        "reason": None,
        "currency": "TRY",
        "matched_hours": 2,
        "priced_hours": 2,
        "plan_cost": Decimal("161"),
        "pyracast_cost": Decimal("120"),
        "savings": Decimal("41"),
    }


def test_lower_mwh_error_can_cost_more() -> None:
    result = plan_financial_scenario(
        [
            PlanScenarioHour(
                Decimal("10"), Decimal("5"), Decimal("12"), Decimal("100"), Decimal("0"), "TRY"
            ),
        ]
    )

    assert result["savings"] == Decimal("-200")


def test_prices_must_cover_every_matched_hour_in_one_currency() -> None:
    missing = PlanScenarioHour(Decimal("0"), Decimal("0"), Decimal("0"), None, None, None)
    try_hour = PlanScenarioHour(
        Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0"), "TRY"
    )
    eur_hour = PlanScenarioHour(
        Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0"), "EUR"
    )

    scenarios: tuple[tuple[list[PlanScenarioHour], str, int, int], ...] = (
        ([], "no_matched_hours", 0, 0),
        ([try_hour, missing], "missing_costs", 2, 1),
        ([try_hour, eur_hour], "mixed_currencies", 2, 2),
    )
    for hours, reason, matched_count, priced_count in scenarios:
        result = plan_financial_scenario(hours)
        assert result == {
            "status": "unavailable",
            "reason": reason,
            "currency": None,
            "matched_hours": matched_count,
            "priced_hours": priced_count,
            "plan_cost": None,
            "pyracast_cost": None,
            "savings": None,
        }

    assert plan_financial_scenario([try_hour])["savings"] == Decimal("0")
    assert scenario_hour_cost(try_hour) == (Decimal("0"), Decimal("0"), Decimal("0"))
    assert scenario_hour_cost(missing) is None
    unsupported = plan_financial_scenario([try_hour], supported_basis=False)
    assert (unsupported["reason"], unsupported["priced_hours"]) == ("unsupported_basis", 0)


def test_unrepresentable_hour_or_total_has_no_monetary_result() -> None:
    unrepresentable_hour = PlanScenarioHour(
        Decimal("1e308"), Decimal("1"), Decimal("2"), Decimal("2"), Decimal("-2"), "TRY"
    )
    finite_hour = PlanScenarioHour(
        Decimal("1e308"), Decimal("1"), Decimal("2"), Decimal("1"), Decimal("1"), "TRY"
    )
    assert scenario_hour_cost(unrepresentable_hour) is None
    assert scenario_hour_cost(finite_hour) is not None

    for priced in ([unrepresentable_hour], [finite_hour, finite_hour]):
        result = plan_financial_scenario(priced)
        assert result["reason"] == "out_of_range"
        assert result["priced_hours"] == len(priced)
        assert (result["plan_cost"], result["pyracast_cost"], result["savings"]) == (
            None,
            None,
            None,
        )


def test_small_savings_survive_large_signed_amounts() -> None:
    actual = Decimal("1e100")
    plan = Decimal("1")
    forecast = Decimal("2")
    charge = PlanScenarioHour(actual, plan, forecast, Decimal("1"), Decimal("1"), "TRY")
    credit = PlanScenarioHour(actual, forecast, plan, Decimal("1"), Decimal("-1"), "TRY")

    assert plan_financial_scenario([charge])["savings"] == Decimal("1")
    result = plan_financial_scenario([charge, credit])
    assert (result["plan_cost"], result["pyracast_cost"], result["savings"]) == (
        Decimal("1"),
        Decimal("-1"),
        Decimal("2"),
    )
