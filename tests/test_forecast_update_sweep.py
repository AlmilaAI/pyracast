from datetime import date, timedelta

import pytest
from django.apps import apps
from django.conf import LazySettings
from django.db import connection
from django.test.utils import CaptureQueriesContext
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.forecast_method.contract import Member
from pyracast.incidents.operations import save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.orchestration.dispatcher import dispatch_cycle
from pyracast.orchestration.kinds import register_actors
from pyracast.plants.models import Plant
from tests.support.forecast_replay import FIRST, ReplayPlant, replay_plant
from tests.support.method_issues import LIVE_SLOT, count_stations

HISTORY_DAYS = (date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27))

pytestmark = pytest.mark.django_db(transaction=True)

ZONE = "Europe/Istanbul"


def _setup(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> ReplayPlant:
    rp = replay_plant(monkeypatch, settings)
    rp.register()
    count_stations(rp.plant, rp.system.admin, LIVE_SLOT - timedelta(days=5), count=10)
    for day in HISTORY_DAYS:
        rp.meters(day, kind="realtime_generation", value="20")
    rp.named_runs(FIRST, (Member.ICON_GLOBAL, Member.GFS), LIVE_SLOT - timedelta(hours=1))
    rp.named_runs(
        FIRST + timedelta(days=1), (Member.ICON_GLOBAL, Member.GFS), LIVE_SLOT - timedelta(hours=1)
    )
    rp.morning(LIVE_SLOT)
    return rp


def test_six_field_dirty_mark_title_notes_no_op_and_morning_issue_race(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    try:
        state_model = apps.get_model("plants", "ForecastUpdateState")
    except LookupError as error:
        raise AssertionError("ForecastUpdateState model does not exist yet") from error

    rp = _setup(monkeypatch, settings)
    assert hasattr(rp.plant, "forecast_updates_dirty_since")
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since is None

    # Save partial outage at 05:35 UTC before next morning issue commits at 05:40 UTC.
    save_at = LIVE_SLOT + timedelta(days=1) - timedelta(minutes=5)
    start, end = local_day_bounds(FIRST, ZONE)
    inc = rp.outage(start, end, recorded_at=save_at, effect="reduced_capacity", panels_mw=60.0)
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since == save_at

    # Morning issue commits at 05:40 UTC before sweep runs!
    next_slot = LIVE_SLOT + timedelta(days=1)
    rp.named_runs(
        FIRST + timedelta(days=2), (Member.ICON_GLOBAL, Member.GFS), next_slot - timedelta(hours=1)
    )
    rp.morning(next_slot)

    # Sweep at 05:43 UTC must still select plant via dirty mark and queue with due_since == save_at.
    sweep_at = next_slot + timedelta(minutes=3)
    rp.at(sweep_at)
    broker = StubBroker()
    actors = register_actors(broker)
    dispatch_cycle(actors, sweep_at)

    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since is None
    states = list(state_model.objects.filter(plant=rp.plant))
    assert states
    assert any(s.due_since == save_at for s in states)

    # Editing title/notes ONLY must NOT stamp dirty_since.
    notes_at = sweep_at + timedelta(minutes=5)
    rp.at(notes_at)
    save_incident(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        rp.plant.pk,
        incident_id=inc.pk,
        expected_revision=inc.revision,
        kind="other",
        title="Edited title only",
        notes="New notes",
        starts_at=start,
        ends_at=end,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=60.0,
    )
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since is None

    # Editing available_dc_mw ONLY (one of the two newly widened fields) MUST stamp dirty_since.
    resize_at = notes_at + timedelta(minutes=1)
    rp.at(resize_at)
    inc.refresh_from_db()
    save_incident(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        rp.plant.pk,
        incident_id=inc.pk,
        expected_revision=inc.revision,
        kind="other",
        title="Edited title only",
        notes="New notes",
        starts_at=start,
        ends_at=end,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=50.0,
    )
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since == resize_at


def test_settled_refused_plant_without_dirty_mark_is_not_selected_or_locked_on_sweep(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    """E1 pin: a plant with only a settled refused row and no dirty mark is never selected
    or locked on a dispatcher cycle; a later record change selects it once."""
    try:
        state_model = apps.get_model("plants", "ForecastUpdateState")
    except LookupError as error:
        raise AssertionError("ForecastUpdateState model does not exist yet") from error

    rp = _setup(monkeypatch, settings)
    now = LIVE_SLOT + timedelta(hours=2)
    rp.at(now)
    state_model.objects.create(
        plant=rp.plant,
        reference_at=LIVE_SLOT,
        slot_at=LIVE_SLOT,
        call_scope="ahead",
        lane="background",
        priority_band=3,
        focus_date=FIRST,
        automatic_candidate=True,
        target_call_fingerprint="a" * 64,
        due_since=now - timedelta(hours=1),
        status="refused",
        last_error="weather_withdrawn",
        available_at=now - timedelta(hours=1),
    )
    Plant.objects.filter(pk=rp.plant.pk).update(forecast_updates_dirty_since=None)

    broker = StubBroker()
    actors = register_actors(broker)
    with CaptureQueriesContext(connection) as queries:
        dispatch_cycle(actors, now)

    plant_locks = [
        q["sql"] for q in queries if "plants_plant" in q["sql"] and "FOR UPDATE" in q["sql"]
    ]
    assert not plant_locks, f"Settled refused plant should not be locked: {plant_locks}"
