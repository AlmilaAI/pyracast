from datetime import UTC, date, datetime, timedelta

import pytest

from pyracast.forecast_method.contract import Member, PlantFacts, Site
from pyracast.method_forecasts.checking import MorningCheck, Progress
from pyracast.method_forecasts.fetching import RunCheck, RunOutcome
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.inputs import WeatherSite
from pyracast.method_forecasts.models import SlotPhase
from pyracast.openmeteo.access import Mode
from pyracast.plants.models import MethodIssue, PlantCapacity, PlantMethodFacts


def test_the_final_window_check_reports_late_weather_after_the_clock_steps_back() -> None:
    reference = datetime(2026, 12, 3, 5, 40, tzinfo=UTC)
    final = datetime(2026, 12, 3, 5, 50, tzinfo=UTC)
    day = date(2026, 12, 4)
    member = Member.GFS
    site = WeatherSite(
        PlantFacts(Site(40, 29, 0), "Europe/Istanbul", (), ()),
        PlantMethodFacts(),
        PlantCapacity(),
        reference,
        Mode.PAID,
        "net_export",
    )
    run = RunCheck(member, gate_run(member, reference), day, RunOutcome.REFUSED, None, True)
    check = MorningCheck(site, final, final - timedelta(seconds=1), Progress(()), (run,), {}, False)

    assert check.late_days([MethodIssue(target_date=day)]) == [day.isoformat()]


@pytest.mark.parametrize(
    "substitute", [RunOutcome.PARTIAL, RunOutcome.COMPLETE, RunOutcome.PERMANENT_GAP]
)
@pytest.mark.parametrize("picked", [False, True])
def test_the_previous_cycle_cannot_replace_the_gate_in_the_check_record(
    substitute: RunOutcome, picked: bool
) -> None:
    reference = datetime(2026, 12, 3, 5, 40, tzinfo=UTC)
    final = datetime(2026, 12, 3, 5, 50, tzinfo=UTC)
    day = date(2026, 12, 5)
    evening = datetime(2026, 12, 2, 18, tzinfo=UTC)
    member = Member.ICON_GLOBAL
    site = WeatherSite(
        PlantFacts(Site(40, 29, 0), "Europe/Istanbul", (), ()),
        PlantMethodFacts(),
        PlantCapacity(),
        reference,
        Mode.PAID,
        "net_export",
    )
    gate = RunCheck(member, gate_run(member, reference), day, RunOutcome.EMPTY, None, True)
    extra = RunCheck(member, evening, day, substitute, 1, True)
    runs = {
        item.value: {"initialised_at": gate_run(item, reference).isoformat()}
        for item in Member
        if item != member
    }
    if picked:
        runs[member.value] = {"initialised_at": evening.isoformat()}
    rows = [
        MethodIssue(
            target_date=target,
            slot_at=reference,
            status="issued",
            inputs={
                "target_runs": runs
                if target == day
                else {
                    item.value: {"initialised_at": gate_run(item, reference).isoformat()}
                    for item in Member
                }
            },
        )
        for target in (date(2026, 12, 3), date(2026, 12, 4), day)
    ]
    check = MorningCheck(site, final, final, Progress(rows), (gate, extra), {}, False)

    assert check.issued(rows)[-1]["fallbacks"] == {member.value: "empty"}
    assert check.late_days(rows) == [day.isoformat()]
    assert check.following(final, set()) == (
        SlotPhase.CATCH_UP,
        datetime(2026, 12, 3, 6, 25, tzinfo=UTC),
    )
# Run once beside this change.
