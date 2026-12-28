from dataclasses import replace
from datetime import date, datetime, timedelta
from importlib import import_module
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from django.apps import apps
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone, translation

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.change_requests.operations import approve_request, submit_incident
from pyracast.change_requests.queries import request_detail
from pyracast.incidents.capacity_timeline import CapacityInService, PartialOutage
from pyracast.incidents.models import (
    ContradictionResolution,
    OpenLossAnswer,
    OutageEffect,
    PartialLossContradiction,
    PlantIncident,
)
from pyracast.incidents.open_losses import (
    OpenLossQuestionKind,
    open_loss_prompts_known_at,
    open_loss_states_for_incidents,
)
from pyracast.incidents.operations import record_open_loss_answer, save_incident
from pyracast.incidents.partial_contradictions import (
    DetectedContradiction,
    _detect_by_hour,
    remaining_capacity_mw,
)
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import open_stop_runtime
from pyracast.method_forecasts.capacity_save import save_capacity
from pyracast.method_forecasts.open_stop_runtime import check_open_stops
from pyracast.notifications.rendering import ForecastMail, format_open_loss_prompt
from pyracast.plants.capacity import (
    Correct,
    OtherGenerationSpec,
    Row,
    StorageSpec,
    Values,
    capacity_rows,
    current_capacity,
)
from pyracast.plants.display_units import display_units_for
from pyracast.plants.models import MeasurementBasis, Plant, ProductionObservation
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.stop_checks import readings_arrived
from pyracast.regions.models import Region, RegionStatus
from pyracast.regions.review import set_review_status
from tests.support.domain import System, make_system
from tests.support.method_issues import enrol_capacity
from tests.support.production_changes import edit, write

pytestmark = pytest.mark.django_db(transaction=True)

ISTANBUL = "Europe/Istanbul"
ZONE = ZoneInfo(ISTANBUL)
START_DAY = date(2026, 12, 14)
YESTERDAY = date(2026, 12, 24)
TODAY = date(2026, 12, 25)
TOMORROW = date(2026, 12, 26)


def _at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=ZONE)


def _midnight(day: date) -> datetime:
    return local_day_bounds(day, ISTANBUL)[0]


def _make_site(
    monkeypatch: pytest.MonkeyPatch,
    *,
    label: str = "",
    dc_mw: float = 14.6,
    ac_mw: float | None = 11.3,
    export_mw: float = 11.3,
    stations: int = 10,
    storage: bool = False,
    other_generation: bool = False,
) -> tuple[System, Plant, Client]:
    monkeypatch.setattr(timezone, "now", lambda: _at(START_DAY, 9))
    system = make_system(approved=True, label=label)
    region = system.region
    region.timezone = ISTANBUL
    region.save(update_fields=["timezone"])
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        region.pk,
        PlantParameters(production_start=date(2026, 10, 1), name="Sunfield"),
        Values(
            export_mw,
            dc_mw,
            inverter_capacity_mw=ac_mw,
            storage_present=storage,
            other_generation_present=other_generation,
        ),
    )
    enrol_capacity(
        plant,
        system.member,
        _at(START_DAY, 9),
        (
            Row(
                entry=1,
                first_day=date(2026, 10, 1),
                export_limit_mw=export_mw,
                dc_capacity_mw=dc_mw,
                inverter_station_count=stations,
                inverter_capacity_mw=ac_mw,
                storage=StorageSpec(present=storage),
                other_generation=OtherGenerationSpec(present=other_generation),
            ),
        ),
    )
    client = Client()
    client.force_login(system.member)
    return system, plant, client


def _record_partial(
    system: System,
    plant: Plant,
    *,
    starts_on: date = START_DAY,
    ends_on: date | None = None,
    effect: str = OutageEffect.STATIONS_OUT,
    stations_out: list[int] | None = None,
    available_dc_mw: float | None = None,
    title: str = "Station fault",
) -> PlantIncident:
    return save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="inverter" if effect == OutageEffect.STATIONS_OUT else "panels",
        title=title,
        notes="",
        starts_at=_midnight(starts_on),
        ends_at=ends_on and _midnight(ends_on),
        effect=effect,
        stations_out=[1, 2, 3, 4]
        if (effect == OutageEffect.STATIONS_OUT and stations_out is None)
        else (stations_out or []),
        available_dc_mw=available_dc_mw,
    )


def _write_hours(
    system: System,
    plant: Plant,
    day: date,
    hourly_mw: dict[int, float],
    *,
    quality: str = "valid",
    now: datetime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: now)
    existing = {
        row.starts_at: row.pk
        for row in ProductionObservation.objects.filter(
            plant=plant,
            is_current=True,
            is_reverted=False,
            starts_at__in=[_at(day, hour) for hour in hourly_mw],
        )
    }
    entries = [
        edit(
            _at(day, hour),
            mw,
            revision_id=existing.get(_at(day, hour)),
            quality=quality,
        )
        for hour, mw in sorted(hourly_mw.items())
    ]
    write(system, plant, entries)


def _outages_url(system: System, plant: Plant) -> str:
    return f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/outages/"


def _sites_url(system: System) -> str:
    return f"/api/tenants/{system.tenant.pk}/sites/"


def test_remaining_capacity_and_peak_rule_boundaries() -> None:
    row = Row(
        entry=1,
        first_day=date(2026, 1, 1),
        export_limit_mw=11.3,
        dc_capacity_mw=14.6,
        inverter_capacity_mw=11.3,
        inverter_station_count=10,
    )
    loss_4 = PartialOutage(_midnight(START_DAY), None, frozenset({1, 2, 3, 4}), None)
    cis = CapacityInService(YESTERDAY, row, (loss_4,))
    # Inverter AC left = 11.3 * 6/10 = 6.78 < 0.90 * 8.76 (7.884) < 11.3.
    cap = remaining_capacity_mw(row, cis, MeasurementBasis.NET_EXPORT)
    assert cap == pytest.approx(6.78)

    # Panel-only loss where 0.90 * DC binds below inverter AC and export limit.
    panel_loss = PartialOutage(_midnight(START_DAY), None, frozenset(), 6.0)
    cap_panels = remaining_capacity_mw(
        row, CapacityInService(YESTERDAY, row, (panel_loss,)), MeasurementBasis.NET_EXPORT
    )
    assert cap_panels == pytest.approx(5.4)

    # Export limit binds when net_export is smaller than remaining inverter AC and 0.90 * DC.
    tight_export = replace(row, export_limit_mw=5.0)
    assert remaining_capacity_mw(tight_export, cis, MeasurementBasis.NET_EXPORT) == pytest.approx(
        5.0
    )
    assert remaining_capacity_mw(
        tight_export, cis, MeasurementBasis.AC_GENERATION
    ) == pytest.approx(6.78)

    # Exactly 1.05 * cap does not trigger; strictly above for 2 consecutive hours triggers.
    outage_stub = PlantIncident(
        id=1,
        effect=OutageEffect.STATIONS_OUT,
        starts_at=_midnight(START_DAY),
        ends_at=None,
        stations_out=[1, 2, 3, 4],
        available_dc_mw=None,
    )
    whole_cap = remaining_capacity_mw(
        row, CapacityInService(YESTERDAY, row, ()), MeasurementBasis.NET_EXPORT
    )

    def detect(hours: list[tuple[datetime, float | None]]) -> DetectedContradiction | None:
        return _detect_by_hour(
            YESTERDAY,
            row,
            outage_stub,
            [outage_stub],
            _midnight(START_DAY),
            hours,
            MeasurementBasis.NET_EXPORT,
            whole_cap,
            {},
        )

    threshold = 1.05 * cap
    assert detect([(_at(YESTERDAY, 12), threshold), (_at(YESTERDAY, 13), threshold)]) is None
    # 1 hour alone does not trigger.
    assert detect([(_at(YESTERDAY, 12), 9.8), (_at(YESTERDAY, 13), 6.5)]) is None
    # 2 hours apart do not trigger.
    assert (
        detect([(_at(YESTERDAY, 11), 9.8), (_at(YESTERDAY, 12), None), (_at(YESTERDAY, 13), 9.8)])
        is None
    )
    run = detect([(_at(YESTERDAY, 12), 9.2), (_at(YESTERDAY, 13), 9.8)])
    assert run is not None
    assert (run.starts_at, run.ends_at, run.peak_mw) == (
        _at(YESTERDAY, 12),
        _at(YESTERDAY, 14),
        9.8,
    )


def test_forgotten_return_asked_on_api_list_and_mail_without_auto_closing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, client = _make_site(monkeypatch)
    outage = _record_partial(system, plant)

    # Yesterday 12:00-14:00 produced 9.8 MW (> 1.05 * 6.78 MW = 7.119 MW).
    _write_hours(
        system,
        plant,
        YESTERDAY,
        {10: 4.5, 11: 6.2, 12: 9.4, 13: 9.8, 14: 6.0},
        now=_at(TODAY, 8),
        monkeypatch=monkeypatch,
    )
    monkeypatch.setattr(timezone, "now", lambda: _at(TODAY, 9))
    check_open_stops(_at(TODAY, 9))

    # Rule 5: meter never ends a partial loss by itself.
    outage.refresh_from_db()
    assert outage.ends_at is None

    contradiction = PartialLossContradiction.objects.get(incident=outage)
    assert contradiction.resolved_at is None
    assert contradiction.starts_at == _at(YESTERDAY, 12)
    assert contradiction.ends_at == _at(YESTERDAY, 14)
    assert contradiction.peak_mw == pytest.approx(9.8)
    assert contradiction.recorded_stations_out_count == 4

    # API exposes the contradiction question and payload.
    resp = client.get(_outages_url(system, plant), {"scope": "open_loss"})
    assert resp.status_code == 200
    (row,) = resp.json()["results"]
    assert row["open_loss_question"] == "meter_contradiction"
    assert row["open_loss_contradiction"] == {
        "starts_at": _at(YESTERDAY, 12)
        .astimezone(ZoneInfo("UTC"))
        .isoformat()
        .replace("+00:00", "Z"),
        "ends_at": _at(YESTERDAY, 14)
        .astimezone(ZoneInfo("UTC"))
        .isoformat()
        .replace("+00:00", "Z"),
        "peak_mw": pytest.approx(9.8),
        "remaining_cap_mw": pytest.approx(6.78),
        "recorded_stations_out_count": 4,
    }

    # Plant list marks open_question for administrator.
    sites = client.get(_sites_url(system)).json()["results"]
    assert sites[0]["open_question"] == {
        "kind": "meter_contradiction",
        "id": row["id"],
        "effect": "stations_out",
    }

    # Mail prompt carries exact design wording in Turkish and clear English.
    prompts = open_loss_prompts_known_at(plant.pk, _at(TODAY, 9), ISTANBUL)
    mail_links = ForecastMail("", "", "", "", "", "")
    units = display_units_for(14.6, "licensed")
    with translation.override("tr"):
        rendered_tr = format_open_loss_prompt(
            prompts, units, mail_links, timezone=ISTANBUL, today=TODAY
        )
    assert rendered_tr["text_loss_lines"] == [
        "Dün 12:00–14:00 arasında 9,8 MW üretildi. "  # noqa: RUF001 -- Turkish copy.
        "4 istasyon devre dışıyken bu olamaz. Hangileri döndü?"  # noqa: RUF001 -- Turkish copy.
    ]
    with translation.override("en"):
        rendered_en = format_open_loss_prompt(
            prompts, units, mail_links, timezone=ISTANBUL, today=TODAY
        )
    assert rendered_en["text_loss_lines"] == [
        "Yesterday between 12:00–14:00, output reached 9.8 MW. "  # noqa: RUF001 -- range.
        "This is not possible with 4 stations out. Which ones are back?"
    ]


def test_sound_plant_and_non_consecutive_hours_are_not_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, _ = _make_site(monkeypatch)
    outage = _record_partial(system, plant)

    # Sound plant within remaining 6/10 capacity (6.78 MW).
    _write_hours(
        system,
        plant,
        YESTERDAY,
        {10: 5.0, 11: 6.5, 12: 6.7, 13: 6.6, 14: 5.5},
        now=_at(TODAY, 8),
        monkeypatch=monkeypatch,
    )
    monkeypatch.setattr(timezone, "now", lambda: _at(TODAY, 9))
    check_open_stops(_at(TODAY, 9))
    assert not PartialLossContradiction.objects.filter(incident=outage).exists()

    # One hour above threshold, plus another hour two hours apart (gap at 12:00).
    _write_hours(
        system,
        plant,
        YESTERDAY,
        {11: 9.8, 12: 6.0, 13: 9.8},
        now=_at(TODAY, 10),
        monkeypatch=monkeypatch,
    )
    monkeypatch.setattr(timezone, "now", lambda: _at(TODAY, 10, 5))
    check_open_stops(_at(TODAY, 10, 5))
    assert not PartialLossContradiction.objects.filter(incident=outage).exists()


def test_contradiction_overrides_seven_day_rest_and_none_suppresses_same_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, client = _make_site(monkeypatch)
    outage = _record_partial(system, plant)

    # Admin answers "still_so" on 22 Dec -> rests 7 days until 29 Dec.
    monkeypatch.setattr(timezone, "now", lambda: _at(date(2026, 12, 22), 10))
    record_open_loss_answer(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=outage.pk,
        expected_revision=outage.revision,
        question=OpenLossQuestionKind.STILL_SO,
    )
    monkeypatch.setattr(timezone, "now", lambda: _at(TODAY, 8))
    assert open_loss_states_for_incidents(plant, [outage], _at(TODAY, 8))[outage.pk].kind is None
    assert client.get(_sites_url(system)).json()["results"][0]["open_question"] is None

    # Yesterday's readings contradict -> overrides the 7-day rest immediately.
    _write_hours(
        system,
        plant,
        YESTERDAY,
        {12: 9.5, 13: 9.8},
        now=_at(TODAY, 8, 5),
        monkeypatch=monkeypatch,
    )
    monkeypatch.setattr(timezone, "now", lambda: _at(TODAY, 9))
    check_open_stops(_at(TODAY, 9))
    state = open_loss_states_for_incidents(plant, [outage], _at(TODAY, 9))[outage.pk]
    assert state.kind == OpenLossQuestionKind.METER_CONTRADICTION
    assert (
        client.get(_sites_url(system)).json()["results"][0]["open_question"]["kind"]
        == "meter_contradiction"
    )

    # Admin clicks "Hiçbiri" (POST .../still-open/ with question=meter_contradiction).
    resp = client.post(
        f"{_outages_url(system, plant)}{outage.pk}/still-open/",
        {
            "expected_revision": outage.revision,
            "question": "meter_contradiction",
            "previous_answer_id": state.latest_answer_id,
        },
        content_type="application/json",
    )
    assert resp.status_code == 200
    assert resp.json()["open_loss_question"] is None
    assert "open_loss_contradiction" not in resp.json()
    outage.refresh_from_db()
    assert outage.ends_at is None
    row = PartialLossContradiction.objects.get(incident=outage)
    assert row.resolution == ContradictionResolution.DISMISSED
    assert row.resolved_by_id == system.member.pk
    assert client.get(_sites_url(system)).json()["results"][0]["open_question"] is None

    # New higher readings the next day do NOT re-ask for the same state.
    _write_hours(
        system,
        plant,
        TODAY,
        {12: 10.1, 13: 10.4},
        now=_at(TOMORROW, 8),
        monkeypatch=monkeypatch,
    )
    monkeypatch.setattr(timezone, "now", lambda: _at(TOMORROW, 9))
    readings_arrived(plant.pk, _at(TODAY, 12), _at(TOMORROW, 9))
    check_open_stops(_at(TOMORROW, 9))
    assert (
        PartialLossContradiction.objects.filter(incident=outage, resolved_at__isnull=True).count()
        == 0
    )

    # Non-state edit (title only) keeps the same loss_state_key -> still not asked again.
    outage = save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=outage.pk,
        expected_revision=outage.revision,
        kind=outage.kind,
        title="Renamed fault",
        notes="Meter verified",
        starts_at=outage.starts_at,
        ends_at=None,
        effect=outage.effect,
        stations_out=list(outage.stations_out),
        available_dc_mw=None,
    )
    check_open_stops(_at(TOMORROW, 9, 5))
    assert (
        PartialLossContradiction.objects.filter(incident=outage, resolved_at__isnull=True).count()
        == 0
    )

    # A changed loss state (3 stations out instead of 4) is weighed against later days only.
    # 7/10 * 11.3 = 7.91 MW -> 1.05 * 7.91 = 8.3055 MW < 10.1 MW.
    outage = save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=outage.pk,
        expected_revision=outage.revision,
        kind=outage.kind,
        title="Three stations left",
        notes="",
        starts_at=outage.starts_at,
        ends_at=None,
        effect=outage.effect,
        stations_out=[1, 2, 3],
        available_dc_mw=None,
    )
    check_open_stops(_at(TOMORROW, 9, 10))
    assert not PartialLossContradiction.objects.filter(
        incident=outage, resolved_at__isnull=True
    ).exists()
    later = TOMORROW + timedelta(days=1)
    _write_hours(
        system, plant, later, {12: 10.1, 13: 10.4}, now=_at(later, 18), monkeypatch=monkeypatch
    )
    monkeypatch.setattr(timezone, "now", lambda: _at(later + timedelta(days=1), 9))
    check_open_stops(_at(later + timedelta(days=1), 9))
    open_new = PartialLossContradiction.objects.get(incident=outage, resolved_at__isnull=True)
    assert open_new.recorded_stations_out_count == 3


def test_hepsi_and_istasyon_sec_answers_update_records_and_resolve_contradiction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # (1) "Hepsi": resolves the whole outage at suggested_return_on.
    system, plant, client = _make_site(monkeypatch)
    outage_all = _record_partial(system, plant)
    _write_hours(
        system,
        plant,
        YESTERDAY,
        {12: 9.5, 13: 9.8},
        now=_at(TODAY, 8),
        monkeypatch=monkeypatch,
    )
    monkeypatch.setattr(timezone, "now", lambda: _at(TODAY, 9))
    check_open_stops(_at(TODAY, 9))
    assert PartialLossContradiction.objects.filter(
        incident=outage_all, resolved_at__isnull=True
    ).exists()

    resolve_all = client.post(
        f"{_outages_url(system, plant)}{outage_all.pk}/resolve/",
        {
            "expected_revision": outage_all.revision,
            "ends_at": _midnight(YESTERDAY).isoformat(),
        },
        content_type="application/json",
    )
    assert resolve_all.status_code == 200
    outage_all.refresh_from_db()
    assert outage_all.ends_at == _midnight(YESTERDAY)
    resolved = PartialLossContradiction.objects.get(incident=outage_all)
    assert resolved.resolution == ContradictionResolution.STATE_CHANGED
    assert resolved.resolved_by_id == system.member.pk
    assert client.get(_sites_url(system)).json()["results"][0]["open_question"] is None

    # (2) "İstasyon seç": returns subset [1, 2], leaves [3, 4] open and resolves old contradiction.
    system2, plant2, client2 = _make_site(monkeypatch, label="part")
    outage_part = _record_partial(system2, plant2)
    _write_hours(
        system2,
        plant2,
        YESTERDAY,
        {12: 9.5, 13: 9.8},
        now=_at(TODAY, 8),
        monkeypatch=monkeypatch,
    )
    monkeypatch.setattr(timezone, "now", lambda: _at(TODAY, 9))
    check_open_stops(_at(TODAY, 9))

    resolve_some = client2.post(
        f"{_outages_url(system2, plant2)}{outage_part.pk}/resolve/",
        {
            "expected_revision": outage_part.revision,
            "ends_at": _midnight(YESTERDAY).isoformat(),
            "stations_back": [1, 2],
        },
        content_type="application/json",
    )
    assert resolve_some.status_code == 200
    outage_part.refresh_from_db()
    assert outage_part.ends_at is None
    assert outage_part.stations_out == [3, 4]
    ended_split = PlantIncident.objects.get(plant=plant2, ends_at=_midnight(YESTERDAY))
    assert ended_split.stations_out == [1, 2]
    old = PartialLossContradiction.objects.filter(
        incident=outage_part, resolution=ContradictionResolution.STATE_CHANGED
    )
    assert old.exists()


def test_panel_only_loss_contradiction_wording_and_dismissal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, client = _make_site(monkeypatch)
    outage = _record_partial(
        system,
        plant,
        effect=OutageEffect.REDUCED_CAPACITY,
        available_dc_mw=6.0,
        title="String fault",
    )
    _write_hours(
        system,
        plant,
        YESTERDAY,
        {12: 8.2, 13: 8.6},
        now=_at(TODAY, 8),
        monkeypatch=monkeypatch,
    )
    monkeypatch.setattr(timezone, "now", lambda: _at(TODAY, 9))
    check_open_stops(_at(TODAY, 9))

    row = PartialLossContradiction.objects.get(incident=outage, resolved_at__isnull=True)
    assert row.recorded_stations_out_count is None
    assert row.remaining_cap_mw == pytest.approx(5.4)

    prompts = open_loss_prompts_known_at(plant.pk, _at(TODAY, 9), ISTANBUL)
    mail_links = ForecastMail("", "", "", "", "", "")
    units = display_units_for(14.6, "licensed")
    with translation.override("tr"):
        rendered_tr = format_open_loss_prompt(
            prompts, units, mail_links, timezone=ISTANBUL, today=TODAY
        )
    assert rendered_tr["text_loss_lines"] == [
        "Dün 12:00–14:00 arasında 8,6 MW üretildi. "  # noqa: RUF001 -- Turkish copy.
        "Devredeki panel gücü 6 MWp iken bu olamaz. Yeniden devrede mi?"
    ]

    resp = client.post(
        f"{_outages_url(system, plant)}{outage.pk}/still-open/",
        {"expected_revision": outage.revision, "question": "meter_contradiction"},
        content_type="application/json",
    )
    assert resp.status_code == 200
    assert (
        PartialLossContradiction.objects.get(pk=row.pk).resolution
        == ContradictionResolution.DISMISSED
    )


@pytest.mark.parametrize(("storage", "other_gen"), [(True, False), (False, True)])
def test_shared_meter_with_battery_or_other_source_raises_no_contradiction(
    monkeypatch: pytest.MonkeyPatch, storage: bool, other_gen: bool
) -> None:
    system, plant, _ = _make_site(monkeypatch, storage=storage, other_generation=other_gen)
    outage = _record_partial(system, plant)
    _write_hours(
        system,
        plant,
        YESTERDAY,
        {12: 10.5, 13: 10.8},
        now=_at(TODAY, 8),
        monkeypatch=monkeypatch,
    )
    monkeypatch.setattr(timezone, "now", lambda: _at(TODAY, 9))
    check_open_stops(_at(TODAY, 9))
    assert not PartialLossContradiction.objects.filter(incident=outage).exists()


def test_invalid_readings_ignored_and_retract_open_contradiction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, _ = _make_site(monkeypatch)
    outage = _record_partial(system, plant)
    _write_hours(
        system,
        plant,
        YESTERDAY,
        {12: 9.5, 13: 9.8},
        now=_at(TODAY, 8),
        monkeypatch=monkeypatch,
    )
    monkeypatch.setattr(timezone, "now", lambda: _at(TODAY, 9))
    check_open_stops(_at(TODAY, 9))
    c = PartialLossContradiction.objects.get(incident=outage, resolved_at__isnull=True)

    # Mark one of the two hours invalid -> breaks consecutive run -> retracts contradiction.
    _write_hours(
        system,
        plant,
        YESTERDAY,
        {13: 9.8},
        quality="invalid",
        now=_at(TODAY, 10),
        monkeypatch=monkeypatch,
    )
    monkeypatch.setattr(timezone, "now", lambda: _at(TODAY, 10, 5))
    check_open_stops(_at(TODAY, 10, 5))
    c.refresh_from_db()
    assert c.resolved_at is not None
    assert c.resolution == ContradictionResolution.RETRACTED
    assert c.resolved_by is None


def test_role_and_tenant_boundaries_and_viewer_proposal_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, admin_client = _make_site(monkeypatch)
    viewer = User.objects.create(username="viewer_c", email="viewer_c@example.com")
    Membership.objects.create(tenant=system.tenant, user=viewer, role=WorkspaceRole.VIEWER)
    viewer_client = Client()
    viewer_client.force_login(viewer)

    other_system = make_system(approved=True, label="other")
    other_client = Client()
    other_client.force_login(other_system.member)

    outage = _record_partial(system, plant)
    _write_hours(
        system,
        plant,
        YESTERDAY,
        {12: 9.5, 13: 9.8},
        now=_at(TODAY, 8),
        monkeypatch=monkeypatch,
    )
    monkeypatch.setattr(timezone, "now", lambda: _at(TODAY, 9))
    check_open_stops(_at(TODAY, 9))

    # Other tenant cannot read or act on this outage.
    assert other_client.get(_outages_url(system, plant)).status_code in (403, 404)
    assert other_client.post(
        f"{_outages_url(system, plant)}{outage.pk}/still-open/",
        {"expected_revision": outage.revision, "question": "meter_contradiction"},
        content_type="application/json",
    ).status_code in (403, 404)

    # Viewer sees contradiction in outages list, cannot mark plant list or directly dismiss/resolve.
    viewer_outages = viewer_client.get(_outages_url(system, plant), {"scope": "open_loss"})
    assert viewer_outages.status_code == 200
    assert viewer_outages.json()["results"][0]["open_loss_question"] == "meter_contradiction"
    assert viewer_client.get(_sites_url(system)).json()["results"][0]["open_question"] is None
    assert (
        viewer_client.post(
            f"{_outages_url(system, plant)}{outage.pk}/still-open/",
            {"expected_revision": outage.revision, "question": "meter_contradiction"},
            content_type="application/json",
        ).status_code
        == 403
    )
    assert (
        viewer_client.post(
            f"{_outages_url(system, plant)}{outage.pk}/resolve/",
            {"expected_revision": outage.revision, "ends_at": _midnight(YESTERDAY).isoformat()},
            content_type="application/json",
        ).status_code
        == 403
    )

    # Viewer submits a return proposal; admin approves -> outage ends & contradiction resolves.
    proposal = submit_incident(
        Member(viewer),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        action="resolve",
        idempotency_key=uuid4(),
        incident_id=outage.pk,
        expected_revision=outage.revision,
        ends_at=_midnight(YESTERDAY),
        reason="All stations back",
    )
    detail = request_detail(Member(system.member), system.tenant.pk, proposal.pk)
    approve_request(
        Member(system.member),
        system.tenant.pk,
        proposal.pk,
        review_fingerprint=detail["review_fingerprint"],
    )
    outage.refresh_from_db()
    assert outage.ends_at == _midnight(YESTERDAY)
    assert (
        PartialLossContradiction.objects.get(incident=outage).resolution
        == ContradictionResolution.STATE_CHANGED
    )
    assert admin_client.get(_sites_url(system)).json()["results"][0]["open_question"] is None


def test_query_count_stays_bounded_as_plants_grow(monkeypatch: pytest.MonkeyPatch) -> None:
    system, first_plant, client = _make_site(monkeypatch)

    def add_plant_with_contradiction(index: int) -> Plant:
        region = Region.objects.create(
            tenant=system.tenant,
            name=f"Site {index}",
            latitude=38.0 + index * 0.01,
            longitude=32.0 + index * 0.01,
            timezone=ISTANBUL,
        )
        set_review_status(region, RegionStatus.APPROVED)
        plant = create_plant(
            Member(system.member),
            system.tenant.pk,
            region.pk,
            PlantParameters(production_start=date(2026, 10, 1), name=f"Plant {index}"),
            Values(11.3, 14.6, inverter_capacity_mw=11.3),
        )
        enrol_capacity(
            plant,
            system.member,
            _at(START_DAY, 9),
            (
                Row(
                    entry=1,
                    first_day=date(2026, 10, 1),
                    export_limit_mw=11.3,
                    dc_capacity_mw=14.6,
                    inverter_station_count=10,
                    inverter_capacity_mw=11.3,
                ),
            ),
        )
        outage = save_incident(
            Member(system.member),
            system.tenant.pk,
            region.pk,
            plant.pk,
            kind="inverter",
            title=f"Fault {index}",
            notes="",
            starts_at=_midnight(START_DAY),
            ends_at=None,
            effect=OutageEffect.STATIONS_OUT,
            stations_out=[1, 2, 3, 4],
            available_dc_mw=None,
        )
        PartialLossContradiction.objects.create(
            plant=plant,
            incident=outage,
            revision=outage.revisions.get(revision=outage.revision),
            starts_at=_at(YESTERDAY, 12),
            ends_at=_at(YESTERDAY, 14),
            peak_mw=9.8,
            remaining_cap_mw=6.78,
            recorded_stations_out_count=4,
            detected_at=_at(TODAY, 9),
        )
        return plant

    # Seed 2 plants total and measure sites list queries.
    outage0 = _record_partial(system, first_plant)
    PartialLossContradiction.objects.create(
        plant=first_plant,
        incident=outage0,
        revision=outage0.revisions.get(revision=outage0.revision),
        starts_at=_at(YESTERDAY, 12),
        ends_at=_at(YESTERDAY, 14),
        peak_mw=9.8,
        remaining_cap_mw=6.78,
        recorded_stations_out_count=4,
        detected_at=_at(TODAY, 9),
    )
    add_plant_with_contradiction(1)

    monkeypatch.setattr(timezone, "now", lambda: _at(TODAY, 9))
    with CaptureQueriesContext(connection) as small_sites:
        resp_small = client.get(_sites_url(system))
    assert resp_small.status_code == 200
    assert all(
        row["open_question"]["kind"] == "meter_contradiction"
        for row in resp_small.json()["results"]
    )

    # Grow to 20 plants (10x) and verify sites list query count does NOT scale with plant count.
    for idx in range(2, 20):
        add_plant_with_contradiction(idx)

    with CaptureQueriesContext(connection) as large_sites:
        resp_large = client.get(_sites_url(system))
    assert resp_large.status_code == 200
    assert len(resp_large.json()["results"]) == 20
    assert all(
        row["open_question"]["kind"] == "meter_contradiction"
        for row in resp_large.json()["results"]
    )
    assert len(large_sites) <= len(small_sites) + 2

    # Also verify outages list query count stays bounded with multiple open losses on one plant.
    with CaptureQueriesContext(connection) as one_loss:
        client.get(_outages_url(system, first_plant), {"scope": "open_loss"})
    for idx in range(5):
        save_incident(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            first_plant.pk,
            kind="panels",
            title=f"Panel loss {idx}",
            notes="",
            starts_at=_midnight(START_DAY + timedelta(days=idx)),
            ends_at=None,
            effect=OutageEffect.REDUCED_CAPACITY,
            stations_out=[],
            available_dc_mw=10.0 - idx * 0.5,
        )
    with CaptureQueriesContext(connection) as many_losses:
        resp_many = client.get(_outages_url(system, first_plant), {"scope": "open_loss"})
    assert resp_many.status_code == 200
    assert len(resp_many.json()["results"]) == 6
    assert len(many_losses) <= len(one_loss) + 2

    # One check_open_stops cycle stays bounded even when > PLANTS_PER_CYCLE plants are due.
    Plant.objects.filter(region__tenant=system.tenant).update(next_stop_check_at=_at(TODAY, 9))
    with CaptureQueriesContext(connection) as cycle_queries:
        check_open_stops(_at(TODAY, 9))
    # 10 plants max per cycle, ~15 queries per plant -> comfortably below 250 queries.
    assert len(cycle_queries) <= 250


def test_detector_edge_cases_and_runtime_update_and_concurrency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.incidents.open_losses import ContradictionEvidence, OpenLossPrompt
    from pyracast.incidents.partial_contradictions import (
        _detect_by_hour,
        detect_partial_contradictions,
    )

    # Non-positive / NaN remaining capacity, multiple runs keeping highest peak, non-contiguous gap.
    row_no_ac = Row(
        entry=1,
        first_day=date(2026, 1, 1),
        export_limit_mw=11.3,
        dc_capacity_mw=10.0,
        inverter_capacity_mw=None,
        inverter_station_count=None,
    )
    assert remaining_capacity_mw(
        row_no_ac,
        CapacityInService(
            YESTERDAY, row_no_ac, (PartialOutage(_midnight(START_DAY), None, frozenset(), 6.0),)
        ),
        MeasurementBasis.AC_GENERATION,
    ) == pytest.approx(5.4)

    # No open partial loss.
    system, plant, _ = _make_site(monkeypatch)
    cfg = plant.current_configuration
    assert cfg is not None
    assert detect_partial_contradictions(plant, cfg, [], {}, _at(TODAY, 9)) == {}

    # Every station out, or no station count, says nothing about what is left.
    outage_all4 = _record_partial(system, plant, stations_out=[1, 2, 3, 4])
    hourly = [(_at(YESTERDAY, 12), 10.0), (_at(YESTERDAY, 13), 10.0)]
    for count in (4, None):
        installed = Row(
            entry=1,
            first_day=date(2026, 1, 1),
            export_limit_mw=11.3,
            dc_capacity_mw=14.6,
            inverter_capacity_mw=11.3,
            inverter_station_count=count,
        )
        whole_cap = remaining_capacity_mw(
            installed, CapacityInService(YESTERDAY, installed, ()), MeasurementBasis.NET_EXPORT
        )
        assert (
            _detect_by_hour(
                YESTERDAY,
                installed,
                outage_all4,
                [outage_all4],
                _midnight(START_DAY),
                hourly,
                MeasurementBasis.NET_EXPORT,
                whole_cap,
                {},
            )
            is None
        )

    # A gap between two contradicting runs commits the first and keeps the higher-peak run.
    installed_10 = Row(
        entry=1,
        first_day=date(2026, 1, 1),
        export_limit_mw=11.3,
        dc_capacity_mw=14.6,
        inverter_capacity_mw=11.3,
        inverter_station_count=10,
    )
    whole_cap_10 = remaining_capacity_mw(
        installed_10, CapacityInService(YESTERDAY, installed_10, ()), MeasurementBasis.NET_EXPORT
    )
    gapped = _detect_by_hour(
        YESTERDAY,
        installed_10,
        outage_all4,
        [outage_all4],
        _midnight(START_DAY),
        [
            (_at(YESTERDAY, 10), 10.5),
            (_at(YESTERDAY, 11), 10.2),
            (_at(YESTERDAY, 14), 8.2),
            (_at(YESTERDAY, 15), 8.4),
        ],
        MeasurementBasis.NET_EXPORT,
        whole_cap_10,
        {},
    )
    assert gapped is not None
    assert (gapped.starts_at, gapped.ends_at) == (_at(YESTERDAY, 10), _at(YESTERDAY, 12))
    assert gapped.peak_mw == pytest.approx(10.5)

    # The first contradicting day stays the evidence, so the question and its return day hold.
    older_day = YESTERDAY - timedelta(days=1)
    _write_hours(
        system,
        plant,
        older_day,
        {12: 9.1, 13: 9.2},
        now=_at(YESTERDAY, 8),
        monkeypatch=monkeypatch,
    )
    monkeypatch.setattr(timezone, "now", lambda: _at(YESTERDAY, 9))
    check_open_stops(_at(YESTERDAY, 9))
    first_c = PartialLossContradiction.objects.get(incident=outage_all4, resolved_at__isnull=True)
    assert first_c.peak_mw == pytest.approx(9.2)

    # Mail wording when contradicting day is older than yesterday (names the date).
    prompts_old = open_loss_prompts_known_at(plant.pk, _at(TODAY, 9), ISTANBUL)
    mail_links = ForecastMail("", "", "", "", "", "")
    units = display_units_for(14.6, "licensed")
    with translation.override("tr"):
        rendered_old = format_open_loss_prompt(
            prompts_old, units, mail_links, timezone=ISTANBUL, today=TODAY
        )
    old_lines = rendered_old["text_loss_lines"]
    assert isinstance(old_lines, list)
    assert any(
        "23 Aralık 2026 12:00–14:00 arasında 9,2" in line  # noqa: RUF001 -- Turkish copy.
        for line in old_lines
    )

    _write_hours(
        system,
        plant,
        YESTERDAY,
        {12: 9.6, 13: 9.9},
        now=_at(TODAY, 8),
        monkeypatch=monkeypatch,
    )
    monkeypatch.setattr(timezone, "now", lambda: _at(TODAY, 9))
    check_open_stops(_at(TODAY, 9))
    first_c.refresh_from_db()
    assert first_c.peak_mw == pytest.approx(9.2)

    # A corrected reading of that day changes the open row in place.
    _write_hours(system, plant, older_day, {13: 9.4}, now=_at(TODAY, 10), monkeypatch=monkeypatch)
    check_open_stops(_at(TODAY, 10))
    first_c.refresh_from_db()
    assert first_c.peak_mw == pytest.approx(9.4)

    # Without capacity rows nothing is compared.
    monkeypatch.setattr(
        "pyracast.incidents.partial_contradictions.capacity_rows",
        lambda _cap: (),
    )
    stated = {outage_all4.pk: _at(START_DAY, 9)}
    assert detect_partial_contradictions(plant, cfg, [outage_all4], stated, _at(TODAY, 9)) == {}
    monkeypatch.undo()

    # Invalid contradiction prompts fail explicitly in rendering.
    bad_no_ev = OpenLossPrompt(
        effect=OutageEffect.STATIONS_OUT,
        since=START_DAY,
        question=OpenLossQuestionKind.METER_CONTRADICTION,
    )
    with pytest.raises(ValueError, match="Invalid contradiction"):
        format_open_loss_prompt((bad_no_ev,), units, mail_links)
    ev = ContradictionEvidence(
        starts_at=_at(YESTERDAY, 12),
        ends_at=_at(YESTERDAY, 14),
        peak_mw=9.8,
        remaining_cap_mw=6.78,
        recorded_stations_out_count=None,
    )
    bad_no_count = OpenLossPrompt(
        effect=OutageEffect.STATIONS_OUT,
        since=START_DAY,
        question=OpenLossQuestionKind.METER_CONTRADICTION,
        contradiction=ev,
    )
    with pytest.raises(ValueError, match="Invalid station contradiction"):
        format_open_loss_prompt((bad_no_count,), units, mail_links)
    bad_effect = OpenLossPrompt(
        effect=OutageEffect.PLANT_STOPPED,
        since=START_DAY,
        question=OpenLossQuestionKind.METER_CONTRADICTION,
        contradiction=ev,
    )
    with pytest.raises(ValueError, match="Invalid contradiction"):
        format_open_loss_prompt((bad_effect,), units, mail_links)


def test_none_of_a_loss_with_an_end_ahead_leaves_its_end_unconfirmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, _ = _make_site(monkeypatch)
    end = TOMORROW + timedelta(days=3)
    outage = _record_partial(system, plant, ends_on=end)
    _write_hours(
        system,
        plant,
        YESTERDAY,
        {12: 9.5, 13: 9.8},
        now=_at(YESTERDAY, 18),
        monkeypatch=monkeypatch,
    )
    monkeypatch.setattr(timezone, "now", lambda: _at(TODAY, 9))
    check_open_stops(_at(TODAY, 9))
    assert _open_contradictions(plant) == {outage.pk}
    _answer_none(system, plant, outage)
    assert _open_contradictions(plant) == set()
    outage.refresh_from_db()
    assert outage.ends_at == _midnight(end)
    assert not OpenLossAnswer.objects.exists()


def _answer_none(system: System, plant: Plant, outage: PlantIncident) -> None:
    record_open_loss_answer(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=outage.pk,
        expected_revision=outage.revision,
        question=OpenLossQuestionKind.METER_CONTRADICTION,
    )


def _open_contradictions(plant: Plant) -> set[int]:
    return set(
        PartialLossContradiction.objects.filter(plant=plant, resolved_at__isnull=True).values_list(
            "incident_id", flat=True
        )
    )


def test_two_records_ask_about_their_own_stations_and_are_weighed_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, client = _make_site(monkeypatch)
    first = _record_partial(system, plant, stations_out=[1, 2], title="First fault")
    second = _record_partial(system, plant, stations_out=[3], title="Second fault")
    _write_hours(
        system, plant, YESTERDAY, {12: 8.4, 13: 8.4}, now=_at(TODAY, 8), monkeypatch=monkeypatch
    )
    check_open_stops(_at(TODAY, 9))
    assert _open_contradictions(plant) == {first.pk, second.pk}

    prompts = open_loss_prompts_known_at(plant.pk, _at(TODAY, 9), ISTANBUL)
    with translation.override("tr"):
        rendered = format_open_loss_prompt(
            prompts,
            display_units_for(14.6, "licensed"),
            ForecastMail("", "", "", "", "", ""),
            timezone=ISTANBUL,
            today=TODAY,
        )
    lines = rendered["text_loss_lines"]
    assert isinstance(lines, list)
    assert [line.split("bu olamaz. ")[1] for line in lines] == [
        "1, 2 numaralı istasyonlardan hangileri döndü?",  # noqa: RUF001 -- Turkish copy.
        "3 numaralı istasyon yeniden devrede mi?",  # noqa: RUF001 -- Turkish copy.
    ]

    # "None" for the first leaves its stations out, so the second question stands.
    _answer_none(system, plant, first)
    readings_arrived(plant.pk, _at(YESTERDAY, 12), _at(TODAY, 10))
    check_open_stops(_at(TODAY, 10))
    assert _open_contradictions(plant) == {second.pk}

    # Once the first is back, the meter no longer contradicts the second.
    response = client.post(
        f"{_outages_url(system, plant)}{first.pk}/resolve/",
        {"expected_revision": first.revision, "ends_at": _midnight(YESTERDAY).isoformat()},
        content_type="application/json",
    )
    assert response.status_code == 200
    check_open_stops(_at(TODAY, 11))
    assert _open_contradictions(plant) == set()


def test_only_days_after_the_loss_was_stated_and_began_are_compared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, _ = _make_site(monkeypatch)
    early = _record_partial(system, plant, stations_out=[5])
    _write_hours(
        system,
        plant,
        YESTERDAY,
        {12: 10.8, 13: 10.9},
        now=_at(YESTERDAY, 18),
        monkeypatch=monkeypatch,
    )
    # The fault came in the afternoon and is recorded the next morning, for its whole first day.
    monkeypatch.setattr(timezone, "now", lambda: _at(TODAY, 8))
    late = _record_partial(system, plant, starts_on=YESTERDAY)
    check_open_stops(_at(TODAY, 9))
    assert _open_contradictions(plant) == {early.pk}
    _write_hours(
        system, plant, TOMORROW, {12: 9.5, 13: 9.8}, now=_at(TOMORROW, 18), monkeypatch=monkeypatch
    )
    after = TOMORROW + timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: _at(after, 0, 5))
    check_open_stops(_at(after, 0, 5))
    assert _open_contradictions(plant) == {early.pk, late.pk}


def test_same_day_readings_are_compared_in_time_for_the_next_morning_mail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, _ = _make_site(monkeypatch)
    outage = _record_partial(system, plant)
    _write_hours(
        system,
        plant,
        TODAY,
        {12: 9.5, 13: 9.8},
        now=_at(TODAY, 14, 15),
        monkeypatch=monkeypatch,
    )
    check_open_stops(_at(TODAY, 14, 15))
    plant.refresh_from_db()
    assert plant.next_stop_check_at == _midnight(TOMORROW)
    monkeypatch.setattr(timezone, "now", lambda: _midnight(TOMORROW))
    check_open_stops(_midnight(TOMORROW))
    assert _open_contradictions(plant) == {outage.pk}


def test_a_loss_entered_ahead_is_compared_once_it_has_begun(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, _ = _make_site(monkeypatch)
    after = YESTERDAY + timedelta(days=5)
    began = YESTERDAY - timedelta(days=1)
    outage = _record_partial(system, plant, starts_on=began, ends_on=after)
    monkeypatch.setattr(timezone, "now", lambda: _at(START_DAY + timedelta(days=1), 9))
    check_open_stops(timezone.now())
    _write_hours(
        system, plant, YESTERDAY, {12: 9.5, 13: 9.8}, now=_at(TODAY, 8), monkeypatch=monkeypatch
    )
    assert _open_contradictions(plant) == {outage.pk}


def test_an_answer_given_while_the_readings_were_compared_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, _ = _make_site(monkeypatch)
    outage = _record_partial(system, plant)
    _write_hours(
        system, plant, YESTERDAY, {12: 9.5, 13: 9.8}, now=_at(TODAY, 8), monkeypatch=monkeypatch
    )
    check_open_stops(_at(TODAY, 9))
    find = open_stop_runtime._find

    def answered_meanwhile(read: Plant, now: datetime) -> open_stop_runtime._Finding:
        finding = find(read, now)
        _answer_none(system, plant, outage)
        return finding

    monkeypatch.setattr(open_stop_runtime, "_find", answered_meanwhile)
    Plant.objects.filter(pk=plant.pk).update(next_stop_check_at=_at(TODAY, 9))
    check_open_stops(_at(TODAY, 9))
    assert _open_contradictions(plant) == set()


def test_no_question_where_the_grid_limit_and_not_the_loss_binds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, _ = _make_site(monkeypatch, export_mw=5.0)
    _record_partial(system, plant)
    _write_hours(
        system, plant, YESTERDAY, {12: 5.3, 13: 5.3}, now=_at(TODAY, 8), monkeypatch=monkeypatch
    )
    check_open_stops(_at(TODAY, 9))
    assert _open_contradictions(plant) == set()


def test_a_battery_reported_later_withdraws_the_question(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant, _ = _make_site(monkeypatch)
    outage = _record_partial(system, plant)
    _write_hours(
        system, plant, YESTERDAY, {12: 9.5, 13: 9.8}, now=_at(TODAY, 8), monkeypatch=monkeypatch
    )
    check_open_stops(_at(TODAY, 9))
    assert _open_contradictions(plant) == {outage.pk}
    (installed,) = capacity_rows(current_capacity(plant.pk))
    monkeypatch.setattr(timezone, "now", lambda: _at(TODAY, 10))
    save_capacity(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        current_capacity(plant.pk).revision,
        Correct(replace(installed, storage=StorageSpec(present=True))),
    )
    check_open_stops(_at(TODAY, 10))
    assert _open_contradictions(plant) == set()


def test_losses_recorded_before_the_readings_were_compared_are_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, _ = _make_site(monkeypatch)
    _, whole, _ = _make_site(monkeypatch, label="whole")
    _record_partial(system, plant)
    Plant.objects.update(next_stop_check_at=None)
    migration = import_module("pyracast.incidents.migrations.0003_check_open_partial_losses")
    with connection.schema_editor() as editor:
        migration._request_checks(apps, editor)
    plant.refresh_from_db()
    whole.refresh_from_db()
    assert plant.next_stop_check_at is not None
    assert whole.next_stop_check_at is None


def test_station_share_of_export_limit_binds_when_inverter_power_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = Row(
        entry=1,
        first_day=date(2026, 1, 1),
        export_limit_mw=10.0,
        dc_capacity_mw=15.0,
        inverter_capacity_mw=None,
        inverter_station_count=10,
    )
    loss_2 = PartialOutage(_midnight(START_DAY), None, frozenset({1, 2}), None)
    # 0.90 * (15 * 8/10) = 10.8 > 10.0 * 8/10 = 8.0 -> stations shrink the limit to 8.0 MW.
    assert remaining_capacity_mw(
        row, CapacityInService(YESTERDAY, row, (loss_2,)), MeasurementBasis.NET_EXPORT
    ) == pytest.approx(8.0)
    # A panel-only loss without inverter power leaves the connection limit at 10.0 MW.
    panel_loss = PartialOutage(_midnight(START_DAY), None, frozenset(), 12.0)
    assert remaining_capacity_mw(
        row, CapacityInService(YESTERDAY, row, (panel_loss,)), MeasurementBasis.NET_EXPORT
    ) == pytest.approx(10.0)

    # End-to-end: 2 of 10 stations out without inverter power -> 9.0 MW > 1.05 * 8.0 triggers.
    system, plant, _ = _make_site(monkeypatch, dc_mw=15.0, ac_mw=None, export_mw=10.0)
    outage = _record_partial(system, plant, stations_out=[1, 2])
    _write_hours(
        system, plant, YESTERDAY, {12: 9.0, 13: 9.2}, now=_at(TODAY, 8), monkeypatch=monkeypatch
    )
    monkeypatch.setattr(timezone, "now", lambda: _at(TODAY, 9))
    check_open_stops(_at(TODAY, 9))
    row_c = PartialLossContradiction.objects.get(incident=outage, resolved_at__isnull=True)
    assert row_c.remaining_cap_mw == pytest.approx(8.0)
    assert row_c.peak_mw == pytest.approx(9.2)
