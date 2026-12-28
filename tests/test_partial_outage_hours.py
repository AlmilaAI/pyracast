"""End-to-end PostgreSQL proofs for partial outages with start and end hours (AVAIL1S7)."""

import io
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any, cast
from uuid import uuid4
from zoneinfo import ZoneInfo

import numpy as np
import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone, translation
from openpyxl import load_workbook

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.change_requests.operations import approve_request, reject_request, submit_incident
from pyracast.change_requests.queries import request_detail
from pyracast.forecast_method.contract import DayForecast
from pyracast.incidents.capacity_in_service import dated_facts_in_service
from pyracast.incidents.capacity_timeline import PartialOutage, capacity_timeline
from pyracast.incidents.models import OutageEffect, PartialLossContradiction, PlantIncident
from pyracast.incidents.open_losses import open_loss_prompts_known_at
from pyracast.incidents.operations import create_incident
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.assumed_state import assumed_state_for_issue
from pyracast.method_forecasts.calculation import Calculation
from pyracast.method_forecasts.capacity_save import StatedStations, with_stated_stations
from pyracast.method_forecasts.forecast_update_impact import incident_impact_for_write
from pyracast.method_forecasts.inputs import Prepared
from pyracast.method_forecasts.issue import compute
from pyracast.method_forecasts.open_stop_runtime import check_open_stops
from pyracast.method_forecasts.other_figure import Assumption
from pyracast.notifications.mail import render_message
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.notifications.preparation import compose, precompute_production
from pyracast.notifications.rendering import ForecastMail, format_open_loss_prompt
from pyracast.plants.capacity import Row, capacity_rows, current_capacity
from pyracast.plants.display_units import display_units_for
from pyracast.plants.models import ProductionObservation
from pyracast.shared_correction.centre_version import OPEN_BLEND_V7
from tests.support.domain import NOW
from tests.support.method_issues import HISTORY_FROM, enrol_capacity
from tests.support.pinned_losses import pinned
from tests.support.production_changes import edit as meter_edit
from tests.support.production_changes import write as meter_write
from tests.support.series_reads import SeriesReads
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.shared_correction import AC_MW, DC_MW, invented_plant
from tests.support.station_losses import DAY, ELEVEN, TODAY, ZONE, scope

pytestmark = pytest.mark.django_db(transaction=True)

HOUR = timedelta(hours=1)
TOMORROW = TODAY + DAY
IST = ZoneInfo(ZONE)
STATIONS_10 = 10
BASE_ALONE = Calculation(OPEN_BLEND_V7, corrected=False)


def _at(day: date, hour: int, minute: int = 0, tz: str = ZONE) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=ZoneInfo(tz))


def _plant_10(
    series_reads: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
    *,
    ac: float = 10.0,
    dc: float = 14.0,
) -> SeriesReads:
    monkeypatch.setattr(timezone, "now", lambda: ELEVEN)
    series_reads.client.force_login(series_reads.system.member)
    enrol_capacity(
        series_reads.plant,
        series_reads.system.admin,
        ELEVEN - 60 * DAY,
        (Row(1, HISTORY_FROM, ac, dc, STATIONS_10, inverter_capacity_mw=ac),),
    )
    return series_reads


def _post_outage(read: SeriesReads, **payload: Any) -> Any:
    return read.client.post(
        read.path("outages"),
        {
            "kind": "maintenance",
            "title": "",
            "notes": "",
            "effect": "stations_out",
            "stations_out": [1, 2, 3, 4],
            "available_dc_mw": None,
            **payload,
        },
        content_type="application/json",
    )


def _compute_day(target: date, *losses: PartialOutage, tz: str = ZONE) -> DayForecast:
    inputs = invented_plant((target,), 69, timezone=tz)
    first = inputs.plant.facts_by_date[0].first_day
    rows = (Row(1, first, AC_MW, DC_MW, STATIONS_10, inverter_capacity_mw=AC_MW),)
    facts = dated_facts_in_service(rows, losses, tz, "net_export")
    prep = Prepared(
        replace(inputs, plant=replace(inputs.plant, facts_by_date=facts)),
        {},
        {},
        {},
        0,
        capacity_periods=capacity_timeline(rows, losses, tz).periods,
    )
    (day,) = compute(BASE_ALONE, prep, inputs.target_days)
    assert isinstance(day, DayForecast)
    return day


def _mw(day: DayForecast) -> np.ndarray[Any, np.dtype[np.float64]]:
    return np.array([hour.power_mw for hour in day.hours], np.float64)


def _excel_hour_rows(data: bytes) -> list[tuple[str, float, float]]:
    wb = load_workbook(io.BytesIO(data), data_only=True)
    ws = wb.active
    assert ws is not None
    all_rows = [tuple(row) for row in ws.iter_rows(values_only=True)]
    heading_idx = next(
        idx for idx, row in enumerate(all_rows) if row[0] in ("Hourly values", "Saatlik değerler")
    )
    header_idx = next(
        idx
        for idx in range(heading_idx + 1, len(all_rows))
        if len(all_rows[idx]) >= 4
        and all_rows[idx][3] in ("Without an outage (MWh)", "Kesintisiz (MWh)")
    )
    rows: list[tuple[str, float, float]] = []
    for row in all_rows[header_idx + 1 :]:
        if not row or row[0] is None:
            break
        clock = row[0].strftime("%H:%M") if hasattr(row[0], "strftime") else str(row[0])[:5]
        assert isinstance(row[2], (int, float))
        assert isinstance(row[3], (int, float))
        rows.append((clock, float(row[2]), float(row[3])))
    return rows


def test_planned_10_to_13_partial_outage_matches_on_page_mail_and_excel(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = _plant_10(series_reads, monkeypatch, ac=AC_MW, dc=DC_MW)
    start, end = _at(TOMORROW, 10), _at(TOMORROW, 13)
    created = _post_outage(read, starts_at=start.isoformat(), ends_at=end.isoformat())
    assert created.status_code == 201, created.json()
    outage = PlantIncident.objects.get(pk=created.json()["id"])

    # Compute whole vs partial day with 4 of 10 stations out from 10:00 to 13:00.
    whole = _compute_day(TOMORROW)
    partial = _compute_day(TOMORROW, PartialOutage(start, end, frozenset({1, 2, 3, 4}), None))
    whole_mw, part_mw = _mw(whole), _mw(partial)

    # Hours outside 10:00..13:00 are bit-for-bit identical; 10, 11, 12 are lowered.
    for idx in range(24):
        if 10 <= idx < 13:
            assert part_mw[idx] < whole_mw[idx]
        else:
            assert part_mw[idx].tobytes() == whole_mw[idx].tobytes()

    # Store the PartOutDay on tomorrow's issue and compare page, mail, and exported workbook.
    from pyracast.method_forecasts.part_out import PartOutDay, recorded_stages

    assert isinstance(partial, PartOutDay)
    by_hour = {
        hour.start.astimezone(IST).hour: float(hour.power_mw)
        for hour in partial.hours
        if hour.power_mw is not None
    }
    offset = (TOMORROW - NOW.date()).days
    issue = read.issue(
        offset,
        issued_at=ELEVEN,
        by_hour=by_hour,
        stages=recorded_stages(partial),
    )
    pinned(issue, outage)

    page = read.read("forecast", date=TOMORROW.isoformat(), resolution_minutes=60)
    assert page["other_figure"]["assumption"] == Assumption.NO_OUTAGE.value
    page_total = page["result"]["daylight"]["energy_mwh"]
    page_other = page["other_figure"]["result"]["daylight"]["energy_mwh"]
    assert page_total < page_other

    # Mail and attachment carry the exact same figure as the page.
    schedule, _ = ReminderSchedule.objects.get_or_create(
        region=read.system.region, defaults={"effective_from": ELEVEN - DAY}
    )
    delivery = NotificationDelivery(
        schedule=schedule,
        scheduled_for=ELEVEN,
        preparation_deadline=ELEVEN + timedelta(minutes=1),
        language="tr",
    )
    pre = precompute_production(delivery, ELEVEN)
    composed = compose(delivery, ELEVEN, plant=read.plant, production=pre)
    days = cast(list[dict[str, Any]], composed.context["days"])
    mail_tomorrow = days[1]
    assert mail_tomorrow["normal"]["daylight"]["energy_mwh"] == pytest.approx(page_total)
    assert mail_tomorrow["other"]["result"]["daylight"]["energy_mwh"] == pytest.approx(page_other)
    msg = render_message(delivery, composed.context, prepared_at=ELEVEN, stale=False)
    mail_xlsx = (
        msg.attachments[0][1]
        if isinstance(msg.attachments[0], tuple)
        else msg.attachments[0].get_content()
    )

    exported = read.client.get(
        read.path("forecast/export") + f"?date={TOMORROW.isoformat()}&resolution_minutes=60"
    )
    assert exported.status_code == 200
    assert _excel_hour_rows(mail_xlsx) == _excel_hour_rows(exported.content)
    excel_rows = _excel_hour_rows(exported.content)
    assert excel_rows
    for clock, forecast_val, other_val in excel_rows:
        if clock in ("10:00", "11:00", "12:00"):
            assert forecast_val < other_val
        else:
            assert forecast_val == pytest.approx(other_val)


def test_running_since_0730_ending_tomorrow_1100_and_returning_at_now(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = _plant_10(series_reads, monkeypatch)
    start, end = _at(TODAY, 7, 30), _at(TOMORROW, 11, 0)
    created = _post_outage(read, kind="fault", starts_at=start.isoformat(), ends_at=end.isoformat())
    assert created.status_code == 201, created.json()
    outage = PlantIncident.objects.get(pk=created.json()["id"])

    # Active in-service DC reflects the running partial loss at 11:00 today.
    listed = read.read("outages")
    assert listed["in_service_dc_mw"] == pytest.approx(14.0 * 6 / 10)

    # Forecast lowers hours before 11:00 tomorrow, leaves 11:00..24:00 bit-equal.
    whole = _compute_day(TOMORROW)
    partial = _compute_day(TOMORROW, PartialOutage(start, end, frozenset({1, 2, 3, 4}), None))
    assert _mw(partial)[11:].tobytes() == _mw(whole)[11:].tobytes()
    assert (_mw(partial)[:11] <= _mw(whole)[:11]).all()
    assert (_mw(partial)[:11] < _mw(whole)[:11]).any()

    # Assumed state is suppressed on a day whose capacity changes mid-day.
    offset = (TOMORROW - NOW.date()).days
    issue = read.issue(offset, issued_at=ELEVEN)
    pinned(issue, outage)
    assert assumed_state_for_issue(issue) is None

    # Once tomorrow 11:00 passes, RAN_OVER mail prompt names 11:00 in TR and EN.
    after_end = _at(TOMORROW, 12, 0)
    prompts = open_loss_prompts_known_at(read.plant.pk, after_end, ZONE)
    assert len(prompts) == 1
    units = display_units_for(14.0, "licensed")
    mail_links = ForecastMail("", "", "", "", "", "")
    with translation.override("tr"):
        tr_lines = format_open_loss_prompt(
            prompts, units, mail_links, timezone=ZONE, today=TOMORROW
        )["text_loss_lines"]
    with translation.override("en"):
        en_lines = format_open_loss_prompt(
            prompts, units, mail_links, timezone=ZONE, today=TOMORROW
        )["text_loss_lines"]
    assert isinstance(tr_lines, list)
    assert isinstance(en_lines, list)
    assert "11:00" in tr_lines[0]
    assert "11:00" in en_lines[0]

    # Also verify non-midnight RAN_OVER wording for panel loss and count-only station loss.
    from pyracast.incidents.open_losses import OpenLossPrompt, OpenLossQuestionKind

    for prompt in (
        OpenLossPrompt(
            effect=OutageEffect.REDUCED_CAPACITY,
            since=TODAY,
            question=OpenLossQuestionKind.RAN_OVER,
            stated_end=end,
        ),
        OpenLossPrompt(
            effect=OutageEffect.STATIONS_OUT,
            since=TODAY,
            stations_out_count=4,
            question=OpenLossQuestionKind.RAN_OVER,
            stated_end=end,
        ),
    ):
        for lang in ("tr", "en"):
            with translation.override(lang):
                rendered = format_open_loss_prompt(
                    (prompt,), units, mail_links, timezone=ZONE, today=TOMORROW
                )["text_loss_lines"]
            assert isinstance(rendered, list)
            assert "11:00" in rendered[0]

    # "Döndü" at 10:15 today (before estimated end) accepts sub-hour now and refuses future.
    monkeypatch.setattr(timezone, "now", lambda: _at(TODAY, 10, 15))
    future_res = read.client.post(
        read.path(f"outages/{outage.pk}/resolve"),
        {"expected_revision": outage.revision, "ends_at": _at(TODAY, 11, 0).isoformat()},
        content_type="application/json",
    )
    assert future_res.status_code == 400
    assert future_res.json()["code"] == "incident_ends_in_future"

    now_res = read.client.post(
        read.path(f"outages/{outage.pk}/resolve"),
        {"expected_revision": outage.revision, "ends_at": _at(TODAY, 10, 15).isoformat()},
        content_type="application/json",
    )
    assert now_res.status_code == 200, now_res.json()
    outage.refresh_from_db()
    assert outage.ends_at == _at(TODAY, 10, 15)


def test_overlapping_and_ten_partial_records_and_clock_change_days(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = _plant_10(series_reads, monkeypatch)
    # Two overlapping losses: [1, 2] 10-13 and [2, 3] 11-15 -> station 2 counted once.
    whole = _compute_day(TOMORROW)
    two = _compute_day(
        TOMORROW,
        PartialOutage(_at(TOMORROW, 10), _at(TOMORROW, 13), frozenset({1, 2}), None),
        PartialOutage(_at(TOMORROW, 11), _at(TOMORROW, 15), frozenset({2, 3}), None),
    )
    whole_mw, two_mw = _mw(whole), _mw(two)
    assert two_mw[:10].tobytes() == whole_mw[:10].tobytes()
    assert two_mw[15:].tobytes() == whole_mw[15:].tobytes()
    # 11:00-13:00 has 3 stations out (7/10), strictly less than 10:00 (8/10) relative to whole.
    assert two_mw[11] / whole_mw[11] < two_mw[10] / whole_mw[10]
    assert two_mw[11] / whole_mw[11] == pytest.approx(0.7, rel=0.05)

    # Ten partial records with distinct hours via API + O(1) queries on list (1 vs 10 records).
    first_res = _post_outage(
        read,
        starts_at=_at(TOMORROW, 7).isoformat(),
        ends_at=_at(TOMORROW, 8).isoformat(),
        stations_out=[1],
    )
    assert first_res.status_code == 201, first_res.json()
    with CaptureQueriesContext(connection) as one_queries:
        one_listed = read.read("outages")
    assert one_listed["count"] == 1
    for idx in range(1, 10):
        res = _post_outage(
            read,
            starts_at=_at(TOMORROW, 7 + idx).isoformat(),
            ends_at=_at(TOMORROW, 8 + idx).isoformat(),
            stations_out=[(idx % 9) + 1],
        )
        assert res.status_code == 201, res.json()
    losses = tuple(
        PartialOutage(row.starts_at, row.ends_at, frozenset(row.stations_out), None)
        for row in PlantIncident.objects.filter(plant=read.plant)
    )
    ten = _compute_day(TOMORROW, *losses)
    ten_mw = _mw(ten)
    assert ten_mw[:7].tobytes() == whole_mw[:7].tobytes()
    assert ten_mw[17:].tobytes() == whole_mw[17:].tobytes()
    with CaptureQueriesContext(connection) as ten_queries:
        listed = read.read("outages")
    assert listed["count"] == 10
    assert len(ten_queries) == len(one_queries)

    # Clock change days (spring-forward 23h and fall-back 25h in Europe/Sofia).
    for dst_day, expected_hours in ((date(2026, 3, 29), 23), (date(2026, 10, 25), 25)):
        sofia = "Europe/Sofia"
        day_start, _ = local_day_bounds(dst_day, sofia)
        end_at = _at(dst_day, 11, tz=sofia)
        dst_whole = _compute_day(dst_day, tz=sofia)
        dst_part = _compute_day(
            dst_day,
            PartialOutage(day_start - 4 * HOUR, end_at, frozenset({1, 2, 3, 4}), None),
            tz=sofia,
        )
        assert len(dst_whole.hours) == expected_hours
        for w_hr, p_hr in zip(dst_whole.hours, dst_part.hours, strict=True):
            if w_hr.start >= end_at:
                assert p_hr.power_mw == w_hr.power_mw
            elif w_hr.power_mw and w_hr.power_mw > 0:
                assert p_hr.power_mw is not None
                assert p_hr.power_mw < w_hr.power_mw


def test_meter_contradiction_judges_by_hours_and_resolves_at_hour(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = _plant_10(series_reads, monkeypatch)
    yesterday = TODAY - DAY
    # Stated at yesterday 12:00: stations 1-4 out from yesterday 12:00.
    monkeypatch.setattr(timezone, "now", lambda: _at(yesterday, 12))
    outage = create_incident(
        *scope(read),
        kind="inverter",
        title="",
        notes="",
        starts_at=_at(yesterday, 12),
        ends_at=None,
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[1, 2, 3, 4],
        available_dc_mw=None,
    )

    def write_meter(hours: dict[int, float], now: datetime) -> None:
        monkeypatch.setattr(timezone, "now", lambda: now)
        existing = {
            row.starts_at: row.pk
            for row in ProductionObservation.objects.filter(
                plant=read.plant,
                is_current=True,
                is_reverted=False,
                starts_at__in=[_at(yesterday, h) for h in hours],
            )
        }
        meter_write(
            read.system,
            read.plant,
            [
                meter_edit(_at(yesterday, h), mw, revision_id=existing.get(_at(yesterday, h)))
                for h, mw in sorted(hours.items())
            ],
        )

    # High production at 09:00-11:00 (BEFORE outage start at 12:00) must NOT contradict.
    write_meter({9: 8.5, 10: 8.8, 12: 4.5, 13: 4.5}, now=_at(TODAY, 8))
    monkeypatch.setattr(timezone, "now", lambda: _at(TODAY, 9))
    check_open_stops(_at(TODAY, 9))
    assert not PartialLossContradiction.objects.filter(
        incident=outage, resolved_at__isnull=True
    ).exists()

    # High production at 13:00-15:00 (COVERED by outage) DOES contradict, starting at 13:00.
    write_meter({13: 8.5, 14: 8.9}, now=_at(TODAY, 9, 30))
    monkeypatch.setattr(timezone, "now", lambda: _at(TODAY, 10))
    check_open_stops(_at(TODAY, 10))
    c = PartialLossContradiction.objects.get(incident=outage, resolved_at__isnull=True)
    assert (c.starts_at, c.ends_at) == (_at(yesterday, 13), _at(yesterday, 15))

    # API exposes starts_at (no suggested_return_on) and resolving at starts_at stores 13:00.
    (row,) = read.read("outages", scope="open_loss")["results"]
    assert "suggested_return_on" not in row["open_loss_contradiction"]
    suggested_at = row["open_loss_contradiction"]["starts_at"]
    res = read.client.post(
        read.path(f"outages/{outage.pk}/resolve"),
        {"expected_revision": outage.revision, "ends_at": suggested_at},
        content_type="application/json",
    )
    assert res.status_code == 200, res.json()
    outage.refresh_from_db()
    assert outage.ends_at == _at(yesterday, 13)


def test_change_request_approved_and_refused_and_viewer_boundary(
    series_reads: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
    django_user_model: type[User],
) -> None:
    read = _plant_10(series_reads, monkeypatch)
    viewer = django_user_model.objects.create_user("hourly-viewer")
    Membership.objects.create(user=viewer, tenant=read.system.tenant, role=WorkspaceRole.VIEWER)

    admin = Member(read.system.member)
    tenant = read.system.tenant.pk

    # Proposal 1: approved.
    req1 = submit_incident(
        *scope(read, viewer),
        action="create",
        idempotency_key=uuid4(),
        values={
            "kind": "maintenance",
            "title": "",
            "notes": "",
            "starts_at": _at(TOMORROW, 10),
            "ends_at": _at(TOMORROW, 13),
            "effect": "stations_out",
            "stations_out": [3, 4],
            "available_dc_mw": None,
        },
    )
    detail1 = request_detail(admin, tenant, req1.pk)
    approve_request(admin, tenant, req1.pk, review_fingerprint=detail1["review_fingerprint"])
    approved = PlantIncident.objects.get(plant=read.plant)
    assert (approved.starts_at, approved.ends_at, approved.stations_out) == (
        _at(TOMORROW, 10),
        _at(TOMORROW, 13),
        [3, 4],
    )

    # Proposal 2: refused.
    req2 = submit_incident(
        *scope(read, viewer),
        action="create",
        idempotency_key=uuid4(),
        values={
            "kind": "maintenance",
            "title": "",
            "notes": "",
            "starts_at": _at(TOMORROW, 14),
            "ends_at": _at(TOMORROW, 16),
            "effect": "stations_out",
            "stations_out": [5, 6],
            "available_dc_mw": None,
        },
    )
    reject_request(admin, tenant, req2.pk, reason="Postponed")
    assert PlantIncident.objects.filter(plant=read.plant).count() == 1

    # Viewer sees the outage and cannot create, edit, or resolve it.
    viewer_client = Client()
    viewer_client.force_login(viewer)
    listed = viewer_client.get(read.path("outages"))
    assert listed.status_code == 200
    assert listed.json()["results"][0]["id"] == approved.pk
    assert (
        viewer_client.post(
            read.path("outages"),
            {
                "kind": "maintenance",
                "title": "",
                "notes": "",
                "starts_at": _at(TOMORROW, 14).isoformat(),
                "ends_at": _at(TOMORROW, 15).isoformat(),
                "effect": "stations_out",
                "stations_out": [1],
                "available_dc_mw": None,
            },
            content_type="application/json",
        ).status_code
        == 403
    )
    assert (
        viewer_client.put(
            read.path(f"outages/{approved.pk}"),
            {
                "expected_revision": approved.revision,
                "kind": "maintenance",
                "title": "",
                "notes": "",
                "starts_at": _at(TOMORROW, 10).isoformat(),
                "ends_at": _at(TOMORROW, 12).isoformat(),
                "effect": "stations_out",
                "stations_out": [3, 4],
                "available_dc_mw": None,
            },
            content_type="application/json",
        ).status_code
        == 403
    )
    assert (
        viewer_client.post(
            read.path(f"outages/{approved.pk}/resolve"),
            {"expected_revision": approved.revision, "ends_at": ELEVEN.isoformat()},
            content_type="application/json",
        ).status_code
        == 403
    )


def test_stated_stations_covers_non_midnight_end_day_and_change_ahead_respects_hours(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = series_reads
    monkeypatch.setattr(timezone, "now", lambda: _at(TODAY, 14, 0))
    read.client.force_login(read.system.member)
    # Two capacity rows, neither with station count; second starts on TOMORROW.
    enrol_capacity(
        read.plant,
        read.system.admin,
        ELEVEN - 60 * DAY,
        (
            Row(1, HISTORY_FROM, 10.0, 14.0, None, inverter_capacity_mw=10.0),
            Row(2, TOMORROW, 12.0, 16.0, None, inverter_capacity_mw=12.0),
        ),
    )
    # Outage spans TODAY 07:30 -> TOMORROW 11:00; with_stated_stations must populate TOMORROW's row.
    with with_stated_stations(
        *scope(read), StatedStations(10, None), _at(TODAY, 7, 30), _at(TOMORROW, 11, 0)
    ):
        created = create_incident(
            *scope(read),
            kind="fault",
            title="",
            notes="",
            starts_at=_at(TODAY, 7, 30),
            ends_at=_at(TOMORROW, 11, 0),
            effect=OutageEffect.STATIONS_OUT,
            stations_out=[1, 2],
            available_dc_mw=None,
        )
    assert created.pk is not None
    rows_after = capacity_rows(current_capacity(read.plant.pk))
    assert [row.inverter_station_count for row in rows_after] == [10, 10]

    # Issue today's forecast; a partial outage that ended BEFORE now (08:00-10:00 at 14:00)
    # leaves no daylight hours ahead changed (`ahead is None`).
    read.issue((TODAY - NOW.date()).days, issued_at=_at(TODAY, 9))
    past_today = PlantIncident(
        plant=read.plant,
        declared_configuration=read.plant.current_configuration,
        kind="fault",
        title="",
        notes="",
        starts_at=_at(TODAY, 8, 0),
        ends_at=_at(TODAY, 10, 0),
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[3, 4],
        available_dc_mw=None,
    )
    impact = incident_impact_for_write(read.plant, past_today, _at(TODAY, 14, 0))
    assert impact.ahead is None

    # Fallback when capacity timeline does not cover the window returns the full daylight span.
    from pyracast.method_forecasts.forecast_update_impact import _partial_change_span

    span_start, span_end = _at(TODAY, 14, 0), _at(TODAY, 17, 0)
    later_only = (Row(1, TOMORROW, 10.0, 14.0, STATIONS_10, inverter_capacity_mw=10.0),)
    assert _partial_change_span(
        later_only, later_only, (), (), ZONE, "net_export", span_start, span_end
    ) == (span_start, span_end)


def test_assumed_state_suppressed_when_capacity_varies_during_day(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = _plant_10(series_reads, monkeypatch, ac=AC_MW, dc=DC_MW)
    all_day = create_incident(
        *scope(read),
        kind="fault",
        title="",
        notes="",
        starts_at=_at(TODAY, 0),
        ends_at=None,
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[1],
        available_dc_mw=None,
    )
    midday = create_incident(
        *scope(read),
        kind="maintenance",
        title="",
        notes="",
        starts_at=_at(TOMORROW, 10),
        ends_at=_at(TOMORROW, 13),
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[2, 3, 4],
        available_dc_mw=None,
    )
    offset = (TOMORROW - NOW.date()).days
    issue = read.issue(offset, issued_at=ELEVEN)
    pinned(issue, all_day, midday)
    assert assumed_state_for_issue(issue) is None

    # Mail and Excel carry no constant "9/10" capacity line when tomorrow varies mid-day.
    schedule, _ = ReminderSchedule.objects.get_or_create(
        region=read.system.region, defaults={"effective_from": ELEVEN - DAY}
    )
    delivery = NotificationDelivery(
        schedule=schedule,
        scheduled_for=ELEVEN,
        preparation_deadline=ELEVEN + timedelta(minutes=1),
        language="en",
    )
    pre = precompute_production(delivery, ELEVEN)
    composed = compose(delivery, ELEVEN, plant=read.plant, production=pre)
    assert composed.context.get("assumed_state") is None
    msg = render_message(delivery, composed.context, prepared_at=ELEVEN, stale=False)
    assert "In service: 9/10" not in str(msg.body)

    # On the day after tomorrow (constant 9/10 all day), assumed_state reports 9/10.
    after_tomorrow = TOMORROW + DAY
    issue2 = read.issue((after_tomorrow - NOW.date()).days, issued_at=ELEVEN)
    pinned(issue2, all_day, midday)
    state2 = assumed_state_for_issue(issue2)
    assert state2 is not None
    assert state2.stations_in_service == 9
    assert state2.since is None


def test_repeated_station_and_panel_outages_ask_latest_return_hour(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.incidents.open_losses import (
        OpenLossQuestionKind,
        open_loss_states_for_incidents,
    )

    read = _plant_10(series_reads, monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: _at(TODAY, 9))
    first = create_incident(
        *scope(read),
        kind="maintenance",
        title="",
        notes="",
        starts_at=_at(TODAY, 12),
        ends_at=_at(TODAY, 13),
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[3],
        available_dc_mw=None,
    )
    second = create_incident(
        *scope(read),
        kind="maintenance",
        title="",
        notes="",
        starts_at=_at(TODAY, 15),
        ends_at=_at(TODAY, 16),
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[3],
        available_dc_mw=None,
    )

    # At 15:30 station 3 is currently out under `second`: no "back since 13:00" question.
    at_1530 = _at(TODAY, 15, 30)
    states_1530 = open_loss_states_for_incidents(read.plant, [first, second], at_1530)
    assert first.pk not in states_1530
    assert open_loss_prompts_known_at(read.plant.pk, at_1530, ZONE) == ()

    # Next morning at 09:00: only 16:00 is asked (13:00 is superseded).
    next_morning = _at(TOMORROW, 9)
    states_next = open_loss_states_for_incidents(read.plant, [first, second], next_morning)
    assert first.pk not in states_next
    assert states_next[second.pk].kind == OpenLossQuestionKind.RAN_OVER
    prompts = open_loss_prompts_known_at(read.plant.pk, next_morning, ZONE)
    assert len(prompts) == 1
    assert prompts[0].stated_end == _at(TODAY, 16)

    # Same for two sequential REDUCED_CAPACITY outages.
    panel1 = create_incident(
        *scope(read),
        kind="panels",
        title="",
        notes="",
        starts_at=_at(TODAY, 12),
        ends_at=_at(TODAY, 13),
        effect=OutageEffect.REDUCED_CAPACITY,
        stations_out=[],
        available_dc_mw=8.0,
    )
    panel2 = create_incident(
        *scope(read),
        kind="panels",
        title="",
        notes="",
        starts_at=_at(TODAY, 15),
        ends_at=_at(TODAY, 16),
        effect=OutageEffect.REDUCED_CAPACITY,
        stations_out=[],
        available_dc_mw=8.0,
    )
    p_states_1530 = open_loss_states_for_incidents(read.plant, [panel1, panel2], at_1530)
    assert panel1.pk not in p_states_1530
    p_states_next = open_loss_states_for_incidents(read.plant, [panel1, panel2], next_morning)
    assert panel1.pk not in p_states_next
    assert p_states_next[panel2.pk].kind == OpenLossQuestionKind.RAN_OVER
    p_prompts = [
        p
        for p in open_loss_prompts_known_at(read.plant.pk, next_morning, ZONE)
        if p.effect == OutageEffect.REDUCED_CAPACITY
    ]
    assert len(p_prompts) == 1
    assert p_prompts[0].stated_end == _at(TODAY, 16)


def test_legacy_pending_midnight_return_approvable_while_new_future_return_refused(
    series_reads: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
    django_user_model: type[User],
) -> None:
    from pyracast.change_requests.models import (
        ChangeRequest,
        ChangeRequestKind,
        IncidentChange,
        IncidentChangeAction,
    )
    from pyracast.errors import DomainError, ErrorCode

    read = _plant_10(series_reads, monkeypatch)
    viewer = django_user_model.objects.create_user("legacy-viewer")
    membership = Membership.objects.create(
        user=viewer, tenant=read.system.tenant, role=WorkspaceRole.VIEWER
    )
    outage = create_incident(
        *scope(read),
        kind="inverter",
        title="",
        notes="",
        starts_at=_at(TODAY - DAY, 0),
        ends_at=None,
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[1, 2],
        available_dc_mw=None,
    )
    coming_midnight = local_day_bounds(TODAY, ZONE)[1]

    # New submission for coming midnight is refused.
    with pytest.raises(DomainError) as exc:
        submit_incident(
            *scope(read, viewer),
            action="resolve",
            idempotency_key=uuid4(),
            incident_id=outage.pk,
            expected_revision=outage.revision,
            ends_at=coming_midnight,
        )
    assert exc.value.code == ErrorCode.INCIDENT_ENDS_IN_FUTURE

    # A legacy pending request persisted before upgrade for coming midnight remains approvable.
    assert read.plant.current_configuration is not None
    legacy_req = ChangeRequest.objects.create(
        plant=read.plant,
        configuration=read.plant.current_configuration,
        kind=ChangeRequestKind.INCIDENT,
        proposed_by=viewer,
        proposer_membership_id=membership.pk,
        idempotency_key=uuid4(),
        payload_sha256="a" * 64,
        reason="Legacy midnight return",
    )
    ChangeRequest.objects.filter(pk=legacy_req.pk).update(created_at=ELEVEN)
    IncidentChange.objects.create(
        request=legacy_req,
        action=IncidentChangeAction.RESOLVE,
        incident=outage,
        expected_revision=outage.revision,
        ends_at=coming_midnight,
    )
    monkeypatch.setattr(timezone, "now", lambda: _at(TODAY, 12))
    admin = Member(read.system.member)
    detail = request_detail(admin, read.system.tenant.pk, legacy_req.pk)
    assert detail["conflict"] is None
    approve_request(
        admin,
        read.system.tenant.pk,
        legacy_req.pk,
        review_fingerprint=detail["review_fingerprint"],
    )
    outage.refresh_from_db()
    assert outage.ends_at == coming_midnight


def test_change_request_approved_after_estimated_end_keeps_ran_over_question(
    series_reads: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
    django_user_model: type[User],
) -> None:
    from pyracast.incidents.open_losses import (
        OpenLossQuestionKind,
        open_loss_states_for_incidents,
    )

    read = _plant_10(series_reads, monkeypatch)
    viewer = django_user_model.objects.create_user("foretold-viewer")
    Membership.objects.create(user=viewer, tenant=read.system.tenant, role=WorkspaceRole.VIEWER)
    admin = Member(read.system.member)
    tenant = read.system.tenant.pk

    # Member proposes at 11:00 a partial loss ending at 12:00; admin approves at 12:05.
    monkeypatch.setattr(timezone, "now", lambda: _at(TODAY, 11))
    req = submit_incident(
        *scope(read, viewer),
        action="create",
        idempotency_key=uuid4(),
        values={
            "kind": "inverter",
            "title": "",
            "notes": "",
            "starts_at": _at(TODAY, 10),
            "ends_at": _at(TODAY, 12),
            "effect": "stations_out",
            "stations_out": [1, 2],
            "available_dc_mw": None,
        },
    )
    monkeypatch.setattr(timezone, "now", lambda: _at(TODAY, 12, 5))
    detail = request_detail(admin, tenant, req.pk)
    approve_request(admin, tenant, req.pk, review_fingerprint=detail["review_fingerprint"])
    approved = PlantIncident.objects.get(plant=read.plant)

    states = open_loss_states_for_incidents(read.plant, [approved], _at(TODAY, 12, 5))
    assert states[approved.pk].kind == OpenLossQuestionKind.RAN_OVER
    prompts = open_loss_prompts_known_at(read.plant.pk, _at(TODAY, 12, 5), ZONE)
    assert len(prompts) == 1
    assert prompts[0].question == OpenLossQuestionKind.RAN_OVER
    assert prompts[0].stated_end == _at(TODAY, 12)

    # Contrast: proposed AFTER the end (at 12:05 for 10:00-12:00) -> NOT foretold, no RAN_OVER.
    req_past = submit_incident(
        *scope(read, viewer),
        action="create",
        idempotency_key=uuid4(),
        values={
            "kind": "inverter",
            "title": "",
            "notes": "",
            "starts_at": _at(TODAY, 10),
            "ends_at": _at(TODAY, 12),
            "effect": "stations_out",
            "stations_out": [5, 6],
            "available_dc_mw": None,
        },
    )
    monkeypatch.setattr(timezone, "now", lambda: _at(TODAY, 12, 10))
    detail_past = request_detail(admin, tenant, req_past.pk)
    approve_request(
        admin, tenant, req_past.pk, review_fingerprint=detail_past["review_fingerprint"]
    )
    past_outage = PlantIncident.objects.exclude(pk=approved.pk).get(plant=read.plant)
    past_states = open_loss_states_for_incidents(read.plant, [past_outage], _at(TODAY, 12, 10))
    assert past_outage.pk not in past_states


@pytest.mark.parametrize("ended", [False, True])
def test_grid_limit_question_agrees_on_page_and_in_saved_mail(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch, ended: bool
) -> None:
    from pyracast.notifications.presentation import open_loss_prompts
    from pyracast.notifications.report_data import serialize_open_loss_prompt

    read = _plant_10(series_reads, monkeypatch)
    response = _post_outage(
        read,
        kind="grid",
        effect="grid_limit",
        stations_out=[],
        starts_at=_at(TODAY, 9).isoformat(),
        ends_at=_at(TOMORROW, 10).isoformat() if ended else None,
        grid_limit_mw=0,
    )
    assert response.status_code == 201, response.json()
    morning = _at(TOMORROW, 11)
    monkeypatch.setattr(timezone, "now", lambda: morning)
    [row] = read.read("outages")["results"]
    expected = "ran_over" if ended else "still_so"
    assert row["open_loss_question"] == expected
    [site] = read.client.get(f"/api/tenants/{read.system.tenant.pk}/sites/").json()["results"]
    assert site["open_question"] == {"kind": expected, "id": row["id"], "effect": "grid_limit"}
    [prompt] = open_loss_prompts_known_at(read.plant.pk, morning, ZONE)
    stored = serialize_open_loss_prompt(prompt)
    assert stored["question"] == expected
    assert stored["grid_limit_mw"] == 0
    with translation.override("en"):
        shown = format_open_loss_prompt(
            open_loss_prompts([stored]),
            display_units_for(14.0, "licensed"),
            ForecastMail("", "", "", "", "", ""),
            timezone=ZONE,
            today=TOMORROW,
        )
    lines = shown["text_loss_lines"]
    assert isinstance(lines, list)
    assert ("Has the grid limit been lifted?" if ended else "No export") in lines[0]
