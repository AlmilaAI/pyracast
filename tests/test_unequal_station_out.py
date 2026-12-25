import pytest

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.assumed_state import assumed_state_for_issue
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.plants.capacity import CapacityStation, Row
from tests.support.forecast_replay import prepare_recorded_issue
from tests.support.method_issues import HISTORY_FROM, enrol_capacity, fake_version
from tests.support.morning import DAY, HOUR, REFERENCE, TICK, TODAY, TOMORROW, Morning
from tests.support.morning import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize(("station", "left_mwp", "left_ac_mw"), [(1, 1.4, 1.0), (2, 7.0, 5.0)])
def test_a_station_out_takes_the_panels_behind_its_own_recorded_power(
    morning: Morning, station: int, left_mwp: float, left_ac_mw: float
) -> None:
    stations = (CapacityStation(1, ac_capacity_mw=5.0), CapacityStation(2, ac_capacity_mw=1.0))
    row = Row(1, HISTORY_FROM, 6.0, 8.4, 2, inverter_capacity_mw=6.0, stations=stations)
    enrol_capacity(morning.plant, morning.system.admin, REFERENCE - 3 * DAY, (row,))
    morning.now = REFERENCE - HOUR
    save_incident(
        WorkspaceMember(morning.system.member),
        morning.system.tenant.pk,
        morning.system.region.pk,
        morning.plant.pk,
        kind="inverter",
        title="Transformer",
        notes="",
        starts_at=local_day_bounds(TODAY, morning.system.region.timezone)[0],
        ends_at=None,
        effect="stations_out",
        stations_out=[station],
        available_dc_mw=None,
    )
    morning.hold_previous()
    fake_version(morning.monkeypatch)
    morning.cycle(REFERENCE + TICK, deliver=False)
    deliver_method_issue(morning.job().pk)
    tomorrow = morning.rows().get(target_date=TOMORROW)
    assert tomorrow.status == "issued"

    prepared = prepare_recorded_issue(tomorrow)
    [*_, fact] = prepared.inputs.plant.facts_by_date
    assert fact.dc_mw == pytest.approx(left_mwp)
    assert prepared.inverter_ac[-1].ac_mw == pytest.approx(left_ac_mw)
    shown = assumed_state_for_issue(tomorrow)
    assert shown is not None
    assert (shown.stations_in_service, shown.station_count) == (1, 2)
    assert shown.panels_mwp == pytest.approx(left_mwp)
# Run once beside this change.
