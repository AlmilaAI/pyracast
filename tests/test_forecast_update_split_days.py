from datetime import timedelta

import pytest

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.plants.models import ForecastUpdateState, MethodIssueVersion
from tests.support.forecast_replay import without_reconcile_time_budget
from tests.support.morning import (
    AFTER,
    HOUR,
    ICON,
    REFERENCE,
    TICK,
    TODAY,
    TOMORROW,
    WINDOW,
    Morning,
    is_gate,
    morning_version,
    weather,
)
from tests.support.morning import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("split", [False, True])
def test_a_partial_outage_updates_days_issued_at_different_checks(
    morning: Morning, split: bool
) -> None:
    """Hour 57 of the 00 UTC run is a daylight hour of the day after tomorrow only."""
    morning_version(morning)
    morning.transport(
        lambda request: (
            weather(request, missing=57)
            if split and is_gate(request, ICON) and morning.now < WINDOW[1]
            else weather(request)
        )
    )
    morning.cycle(REFERENCE + TICK)
    morning.cycle(WINDOW[1] + TICK)
    issued = {row.target_date: row for row in morning.rows().filter(status="issued")}
    assert set(issued) == {TODAY, TOMORROW, AFTER}
    assert issued[TOMORROW].slot_at == issued[AFTER].slot_at == REFERENCE
    assert (issued[TOMORROW].issued_at != issued[AFTER].issued_at) is split

    morning.now = REFERENCE + HOUR
    save_incident(
        WorkspaceMember(morning.system.member),
        morning.system.tenant.pk,
        morning.system.region.pk,
        morning.plant.pk,
        kind="grid",
        title="Half the panels out",
        notes="",
        starts_at=local_day_bounds(TODAY, morning.system.region.timezone)[0],
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=30.0,
    )
    morning.now += timedelta(minutes=1)
    with without_reconcile_time_budget():
        reconcile_forecast_updates(morning.now)
    for state in ForecastUpdateState.objects.filter(plant=morning.plant):
        deliver_forecast_update(state.pk, bypass_admission=True)

    updated = set(MethodIssueVersion.objects.values_list("issue__target_date", flat=True))
    assert updated == {TODAY, TOMORROW, AFTER}
# Run once beside this change.
