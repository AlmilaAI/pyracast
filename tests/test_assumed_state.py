from datetime import UTC, date, datetime, timedelta
from html import unescape
from typing import cast
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.change_requests.operations import submit_incident
from pyracast.errors import DomainError, ErrorCode
from pyracast.incidents.models import PlantIncident
from pyracast.incidents.open_losses import OpenLossQuestionKind, open_loss_prompts_known_at
from pyracast.incidents.operations import (
    finish_incident,
    record_open_loss_answer,
    save_incident,
)
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.notifications.mail import build_message, render_message
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.notifications.preparation import compose, prepare_delivery
from pyracast.notifications.scheduler import enqueue_due
from pyracast.plants.capacity import Row
from pyracast.plants.models import Plant
from tests.support.budgets import assert_scale_invariant
from tests.support.change_request_boundaries import approve, make_request_case
from tests.support.concurrency import behind_open_transaction
from tests.support.domain import NOW, System
from tests.support.invariants import stored_again
from tests.support.method_issues import HISTORY_FROM, enrol_capacity, neutral_plant
from tests.support.morning import (
    DAY,
    MINUTE,
    REFERENCE,
    TICK,
    TODAY,
    TOMORROW,
    Morning,
    morning_version,
)
from tests.support.morning import morning as morning
from tests.support.notifications import save_forecast_schedule
from tests.support.outage_cards import outage_card
from tests.support.pinned_losses import pinned
from tests.support.series_reads import SeriesReads
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.support_visits import changes, editing_on, operator_in_visit, support_headers

pytestmark = pytest.mark.django_db(transaction=True)
ZONE = "Europe/Istanbul"


def midnight(day: date) -> datetime:
    return local_day_bounds(day, ZONE)[0]


def loss(
    system: System,
    plant: Plant,
    day: date,
    *,
    station: int | None = None,
    panels: float | None = None,
    end: date | None = None,
) -> PlantIncident:
    return save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="inverter",
        title="Fault",
        notes="",
        starts_at=midnight(day),
        ends_at=midnight(end) if end else None,
        effect="stations_out" if station else "reduced_capacity" if panels else "plant_stopped",
        stations_out=[station] if station else [],
        available_dc_mw=panels,
    )


def test_unchanged_return_validation_viewer_proposal_and_support_visit_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    system, plant = case.system, case.plant
    today = midnight(NOW.date())
    started = loss(system, plant, NOW.date(), panels=100)
    with pytest.raises(DomainError) as refused:
        finish_incident(
            *case.scope(system.member), incident_id=started.pk, expected_revision=1, ends_at=today
        )
    assert refused.value.code == ErrorCode.INCIDENT_ENDS_BEFORE_START
    started.refresh_from_db()
    assert started.ends_at is None
    assert started.cancelled_at is None
    previous = loss(system, plant, NOW.date() - DAY, panels=90)
    proposed = submit_incident(
        *case.scope(case.proposer),
        action="resolve",
        idempotency_key=uuid4(),
        incident_id=previous.pk,
        expected_revision=1,
        ends_at=today,
    )
    previous.refresh_from_db()
    assert proposed.status == "pending"
    assert previous.ends_at is None
    approve(case, proposed)
    previous.refresh_from_db()
    assert previous.ends_at == today
    other = loss(system, plant, NOW.date() - 2 * DAY, panels=80)
    client, visit = operator_in_visit(system.tenant)
    path = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}"
        f"/plants/{plant.pk}/outages/{other.pk}/resolve/"
    )
    body = {"expected_revision": 1, "ends_at": today.isoformat()}
    denied = client.post(
        path, body, content_type="application/json", headers=support_headers(client, visit)
    )
    assert denied.status_code == 403
    assert denied.json()["code"] == "support_read_only"
    other.refresh_from_db()
    assert other.ends_at is None
    assert not changes().objects.exists()
    editing_on(client, visit)
    saved = client.post(
        path, body, content_type="application/json", headers=support_headers(client, visit)
    )
    assert saved.status_code == 200
    other.refresh_from_db()
    assert other.ends_at == today
    assert changes().objects.get().visit_id == visit.pk


def scheduled(system: System, at: datetime) -> NotificationDelivery:
    return NotificationDelivery(
        schedule=ReminderSchedule.objects.create(region=system.region, effective_from=at - DAY),
        scheduled_for=at,
        preparation_deadline=at + MINUTE,
        language="en",
    )


def test_december_live_plant_assumed_state_and_open_loss_in_api_and_mail(
    series_reads: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read = series_reads
    system, plant = read.system, read.plant
    at = REFERENCE.replace(day=14, hour=7, minute=0)
    monkeypatch.setattr(timezone, "now", lambda: at - DAY)
    read.client.force_login(system.member)
    enrol_capacity(plant, system.admin, at - 2 * DAY, (Row(1, date(2026, 3, 8), 100, 130.48, 28),))
    still_open = loss(system, plant, date(2026, 12, 7), panels=122)
    monkeypatch.setattr(timezone, "now", lambda: at)
    records = [
        loss(system, plant, date(2026, 7, 18), station=4, end=date(2026, 12, 14)),
        loss(system, plant, date(2026, 10, 25), station=10, end=date(2026, 12, 10)),
        loss(system, plant, date(2026, 10, 25), station=12, end=date(2026, 12, 12)),
        still_open,
    ]
    offset = (date(2026, 12, 15) - NOW.date()).days
    tomorrow = pinned(read.issue(offset, issued_at=at), *records)
    expected = {
        "stations_in_service": 28,
        "station_count": 28,
        "panels_mwp": 122.0,
        "since": None,
        "whole_plant": False,
        "stations_back": 0,
    }
    forecast = read.forecast(offset)
    assert forecast["assumed_state"] == expected
    from pyracast.method_forecasts.assumed_state import assumed_state_for_issue

    for day, count, panels in ((10, 26, 121.16), (12, 27, 122.0)):
        tomorrow.target_date = date(2026, 12, day)
        state = assumed_state_for_issue(tomorrow)
        assert state
        assert state.stations_in_service == count
        assert state.panels_mwp == pytest.approx(panels)
        assert state.since is None
    delivery = scheduled(system, at)
    context = compose(delivery, at).context
    assert context["open_losses"] == [
        {
            "effect": "reduced_capacity",
            "since": "2026-12-07",
            "question": "still_so",
            "panels_mwp": 122.0,
            "stations_out_count": None,
        }
    ]
    for language, prompt in (
        (
            "en",
            "Only 122 MWp of panel capacity in service since 7 Dec 2026. Still so?",
        ),
        (
            "tr",
            "7 Aral\u0131k 2026 tarihinden beri yaln\u0131zca 122 MWp panel gücü devrede. "
            "Hâlâ böyle mi?",
        ),
    ):
        delivery.language = language
        message = render_message(delivery, context, prepared_at=at, stale=False)
        html = unescape(str(message.alternatives[0][0]))
        assert "Assumes:" not in message.body
        assert "Varsay\u0131m:" not in message.body
        for body in (message.body, html.replace("\xa0", " ")):
            assert body.count(prompt) == 1
            assert body.count(f"/app/w/{system.tenant.pk}/plants/{system.region.pk}/outages/") == 1


def test_the_mail_asks_whether_an_open_full_stop_still_stands(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = series_reads
    system, plant = read.system, read.plant
    at = REFERENCE.replace(year=2027, month=1, day=4)
    monkeypatch.setattr(timezone, "now", lambda: at - timedelta(hours=12))
    save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="grid",
        title="Transformer",
        notes="",
        starts_at=midnight(date(2027, 1, 3)) + timedelta(hours=9, minutes=30),
        ends_at=None,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    delivery = scheduled(system, at)
    context = compose(delivery, at).context
    assert context["open_losses"] == [
        {
            "effect": "plant_stopped",
            "since": "2027-01-03",
            "since_clock": "09:30",
            "question": "still_so",
            "panels_mwp": None,
            "stations_out_count": None,
        }
    ]
    for language, prompt in (
        ("en", "The plant is recorded as stopped since 3 Jan 2027 09:30. Has production resumed?"),
        (
            "tr",
            "Kay\u0131tlara göre santral 3 Ocak 2027 09:30 itibar\u0131yla duruyor. "
            "Üretim yeniden başlad\u0131 m\u0131?",
        ),
    ):
        delivery.language = language
        message = render_message(delivery, context, prepared_at=at, stale=False)
        html = unescape(str(message.alternatives[0][0]))
        for body in (message.body, html.replace("\xa0", " ")):
            assert body.count(prompt) == 1


@pytest.mark.parametrize("panels", [None, 80])
def test_the_mail_asks_about_a_loss_only_from_the_day_after_it_was_stated(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch, panels: float | None
) -> None:
    system, plant = series_reads.system, series_reads.plant
    at = REFERENCE.replace(year=2027, month=1, day=4)
    monkeypatch.setattr(timezone, "now", lambda: at - MINUTE)
    record = loss(system, plant, date(2027, 1, 3), panels=panels)
    delivery = scheduled(system, at)

    def asked(moment: datetime) -> int:
        return len(cast(list[object], compose(delivery, moment).context["open_losses"]))

    assert (asked(at), asked(at + DAY)) == (0, 1)
    monkeypatch.setattr(timezone, "now", lambda: at + DAY)
    save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=record.pk,
        expected_revision=1,
        kind=record.kind,
        title=record.title,
        notes=record.notes,
        starts_at=record.starts_at - DAY,
        ends_at=None,
        effect=record.effect,
        stations_out=[],
        available_dc_mw=panels,
    )
    assert (asked(at + DAY + MINUTE), asked(at + 2 * DAY)) == (0, 1)


def test_one_open_station_loss_dates_the_forecast_and_both_mails(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = series_reads
    system, plant = read.system, read.plant
    at = REFERENCE.replace(year=2027, month=1, day=4)
    monkeypatch.setattr(timezone, "now", lambda: at - DAY)
    read.client.force_login(system.member)
    enrol_capacity(plant, system.admin, at - 2 * DAY, (Row(1, HISTORY_FROM, 100, 130.48, 28),))
    record = loss(system, plant, date(2027, 1, 3), station=4)
    monkeypatch.setattr(timezone, "now", lambda: at)
    offset = (at.date() + DAY - NOW.date()).days
    pinned(read.issue(offset, issued_at=at), record)
    state = read.forecast(offset)["assumed_state"]
    assert state["since"] == "2027-01-03"
    assert state["stations_in_service"] == 27
    assert state["panels_mwp"] == pytest.approx(125.82)
    delivery = scheduled(system, at)
    context = compose(delivery, at).context
    for language, prompt in (
        (
            "en",
            "Inverter station 4 out since 3 Jan 2027, counted as out for tomorrow. Still out?",
        ),
        (
            "tr",
            "4 numaral\u0131 inverter istasyonu 3 Ocak 2027 tarihinden beri "
            "devre d\u0131\u015f\u0131; yar\u0131n\u0131n tahmininde de devre d\u0131\u015f\u0131 "
            "say\u0131l\u0131yor. H\u00e2l\u00e2 devre d\u0131\u015f\u0131 m\u0131?",
        ),
    ):
        delivery.language = language
        message = render_message(delivery, context, prepared_at=at, stale=False)
        assert "Assumes:" not in message.body
        assert "Varsay\u0131m:" not in message.body
        assert prompt in message.body.splitlines()
        html = unescape(str(message.alternatives[0][0]))
        day = "3 Jan 2027" if language == "en" else "3 Ocak 2027"
        formatted = prompt.replace(day, day.replace(" ", "\xa0"))
        assert f">{formatted}<" in html


@pytest.mark.parametrize("second_day", [0, 1])
def test_every_open_loss_must_share_the_date_even_when_the_lower_limit_hides_one(
    series_reads: SeriesReads, second_day: int
) -> None:
    read = series_reads
    day = NOW.date() - DAY
    closed = loss(read.system, read.plant, day - 2 * DAY, panels=85, end=day - DAY)
    lower = loss(read.system, read.plant, day, panels=70)
    other = loss(read.system, read.plant, day + second_day * DAY, panels=80)
    pinned(read.issue(1, issued_at=NOW), closed, lower, other)
    state = read.forecast(1)["assumed_state"]
    assert state["panels_mwp"] == 70
    assert state["since"] == (None if second_day else day.isoformat())


def test_assumed_state_edge_cases_and_immutability(series_reads: SeriesReads) -> None:
    from pyracast.method_forecasts.assumed_state import assumed_state_for_issue

    read = series_reads
    plant, system = read.plant, read.system
    original = pinned(read.issue(1, issued_at=NOW - 3 * MINUTE))
    whole = read.forecast(1)["assumed_state"]
    assert whole == {
        "stations_in_service": None,
        "station_count": None,
        "whole_plant": True,
        "stations_back": 0,
        "panels_mwp": 92,
        "since": HISTORY_FROM.isoformat(),
    }
    original.facts.history_from = NOW.date()
    state = assumed_state_for_issue(original)
    assert state
    assert state.since is None
    for days, since in ((30, None), (1, None), (0, NOW.date())):
        record = loss(system, plant, NOW.date() - days * DAY, panels=80)
        state = assumed_state_for_issue(pinned(original, record))
        assert state
        assert state.since == since
        assert not state.whole_plant
        finish_incident(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            incident_id=record.pk,
            expected_revision=1,
            cancel=True,
        )
    pinned(original)
    enrol_capacity(plant, system.admin, NOW - MINUTE, (Row(1, HISTORY_FROM, 76, 130.48, 28),))
    closed = loss(system, plant, NOW.date() - 3 * DAY, station=5, end=NOW.date() - DAY)
    latest = pinned(read.issue(1, issued_at=NOW - MINUTE), closed)
    before_stop = read.forecast(1)
    assert before_stop["assumed_state"]["whole_plant"] is True
    stop = loss(system, plant, NOW.date())
    shown = read.forecast(1)
    assert shown["outage_scenario"]["status"] == "estimated"
    assert shown["assumed_state"]["whole_plant"]
    delivery = scheduled(system, NOW)
    for language, forbidden in (
        ("en", ("Apart from the recorded full outage:", "Assumes:", "whole plant in service")),
        (
            "tr",
            (
                "Kay\u0131tl\u0131 tam kesinti d\u0131ş\u0131nda:",
                "Varsay\u0131m:",
                "santralin tamam\u0131 devrede",
            ),
        ),
    ):
        delivery.language = language
        text = render_message(
            delivery, compose(delivery, NOW).context, prepared_at=NOW, stale=False
        ).body
        for phrase in forbidden:
            assert phrase not in text
    original_forecast = read.forecast(1, forecast_id=original.pk)
    assert original_forecast["assumed_state"] == whole
    records = [
        loss(system, plant, NOW.date() - 2 * DAY, panels=110),
        loss(system, plant, NOW.date() - DAY, panels=100),
        loss(system, plant, NOW.date(), station=4),
        loss(system, plant, NOW.date(), station=4),
    ]
    pinned(latest, stop, closed, *records)
    before = read.forecast(1)["assumed_state"]
    assert before == {
        "stations_in_service": 27,
        "station_count": 28,
        "panels_mwp": 100,
        "since": None,
        "whole_plant": False,
        "stations_back": 0,
    }
    finish_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=records[1].pk,
        expected_revision=1,
        cancel=True,
    )
    after = read.forecast(1)
    assert after["assumed_state"] is None
    assert "outage_adjusted" in after["result"]["quality_flags"]
    assert after["result"]["energy_mwh"] == 0
    frozen = assumed_state_for_issue(latest)
    assert frozen
    assert {k: v for k, v in frozen.as_dict().items() if k != "losses"} == before
    assert read.forecast(1, forecast_id=latest.pk)["assumed_state"] is None


def test_pre_pin_silent_and_damaged_evidence_omits_line_and_logs_fault(
    series_reads: SeriesReads,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read = series_reads
    row = read.issue(1)
    caplog.clear()
    forecast = read.forecast(1)
    assert forecast["assumed_state"] is None
    assert "forecast_read_fault" not in caplog.text
    record = loss(read.system, read.plant, NOW.date() - DAY, panels=75)
    pinned(row, record)
    inputs = row.inputs
    first = record.revisions.get()
    finish_incident(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        incident_id=record.pk,
        expected_revision=1,
        cancel=True,
    )
    second = record.revisions.get(revision=2)
    other, plant = neutral_plant(monkeypatch, label="other")
    foreign = loss(other, plant, NOW.date(), panels=80).revisions.get()
    delivery = scheduled(read.system, NOW)
    for damage in (
        [],
        {"incident_revision_ids": []},
        {"facts_sha256": "bad"},
        *(
            {**inputs, "incident_revision_ids": ids}
            for ids in ([True], ["1"], [first.pk] * 2, [foreign.pk], [first.pk, second.pk])
        ),
        {**inputs, "site": {"timezone": "bad/zone"}},
        {**inputs, "facts_sha256": "changed"},
        inputs,
    ):
        if damage is inputs:
            stored_again(first, snapshot={**first.snapshot, "available_dc_mw": 62})
        stored_again(row, inputs=damage)
        caplog.clear()
        shown = read.forecast(1)
        assert shown["result"]
        assert shown["assumed_state"] is None
        assert caplog.text.count("forecast_read_fault") == 1
        assert f"record=method_issue:{row.pk}" in caplog.text
        caplog.clear()
        context = compose(delivery, NOW).context
        message = render_message(delivery, context, prepared_at=NOW, stale=False)
        assert message.attachments
        assert "Assumes:" not in message.body
        assert "assumption unavailable" not in message.body
        assert "In service:" not in message.body
        assert caplog.text.count("forecast_read_fault") == 1


def test_return_and_concurrent_morning_claim_pin_assumed_state(morning: Morning) -> None:
    from pyracast.method_forecasts.assumed_state import assumed_state_for_issue

    system, plant = morning.system, morning.plant
    morning.now = REFERENCE - 2 * MINUTE
    record = loss(system, plant, TODAY - DAY, panels=80)
    read = SeriesReads(system, plant, morning.facts, Client())
    previous = pinned(read.issue((TOMORROW - NOW.date()).days, issued_at=morning.now), record)
    before = assumed_state_for_issue(previous)
    assert before
    assert before.panels_mwp == 80
    assert not before.whole_plant
    morning.hold_previous()
    morning_version(morning)
    morning.cycle(REFERENCE + TICK, deliver=False)
    job = morning.job().pk
    morning.now = REFERENCE - MINUTE

    def finish() -> int:
        closed = finish_incident(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            incident_id=record.pk,
            expected_revision=1,
            ends_at=midnight(TODAY),
        )
        return closed.revisions.get(revision=2).pk

    def claim() -> None:
        morning.now = REFERENCE + TICK
        deliver_method_issue(job)

    revision, _ = behind_open_transaction(finish, claim)
    current = morning.rows().exclude(pk=previous.pk).get(target_date=TOMORROW)
    assert current.inputs["incident_revision_ids"] == [revision]
    after = assumed_state_for_issue(current)
    assert after
    assert after.whole_plant
    assert after.since == TODAY
    assert after.panels_mwp == 100
    assert assumed_state_for_issue(previous) == before


def test_invalid_loss_period_effect_or_coverage_cannot_describe_a_forecast(
    series_reads: SeriesReads,
) -> None:
    from pyracast.method_forecasts.assumed_state import assumed_state_for_issue
    from pyracast.stored_data import DamagedStoredDataError

    record = loss(series_reads.system, series_reads.plant, NOW.date(), panels=70)
    issue = pinned(series_reads.issue(1), record)
    revision = record.revisions.get()
    snapshot = revision.snapshot
    for damage in (
        {"cancelled_at": NOW.isoformat()},
        {"ends_at": snapshot["starts_at"]},
        {"available_dc_mw": None},
        {"stations_out": [3]},
    ):
        stored_again(revision, snapshot={**snapshot, **damage})
        with pytest.raises(DamagedStoredDataError):
            assumed_state_for_issue(issue)
    stored_again(revision, snapshot=snapshot)
    issue.target_date = NOW.date()
    state = assumed_state_for_issue(issue)
    assert state
    assert state.since == NOW.date()
    issue.facts.history_from = NOW.date() + DAY
    with pytest.raises(DamagedStoredDataError):
        assumed_state_for_issue(issue)


def test_open_losses_need_an_unambiguous_composition_time() -> None:
    from pyracast.incidents.open_losses import open_loss_prompts_known_at

    with pytest.raises(ValueError, match="aware"):
        open_loss_prompts_known_at(1, NOW.replace(tzinfo=None), ZONE)


def test_region_without_a_plant_has_no_assumption_or_outage_question(
    series_reads: SeriesReads,
) -> None:
    from pyracast.notifications.report_data import report_context

    delivery = scheduled(series_reads.system, NOW)
    context = report_context(delivery, {}, plant=None, known_at=NOW)
    assert context["open_losses"] == []
    message = render_message(delivery, context, prepared_at=NOW, stale=False)
    for body in (message.body, str(message.alternatives[0][0])):
        assert "Assumes:" not in body
        assert "/outages/" not in body


def test_current_and_historical_outages_disagree_only_after_the_return_is_known(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.incidents.evidence import select_incidents

    system, plant = series_reads.system, series_reads.plant
    start = midnight(NOW.date())
    records = [loss(system, plant, NOW.date() - DAY, panels=p) for p in (70, 75)]
    monkeypatch.setattr(timezone, "now", lambda: NOW + MINUTE)
    for record, cancel in zip(records, (True, False), strict=True):
        finish_incident(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            incident_id=record.pk,
            expected_revision=1,
            cancel=cancel,
            ends_at=None if cancel else start,
        )
    assert select_incidents(plant.pk, start, start + DAY, NOW + MINUTE) == ()
    before = select_incidents(plant.pk, start, start + DAY, NOW)
    assert [row.incident_id for row in before] == [record.pk for record in records]


def test_station_return_question_names_stations_and_tomorrow_basis_once(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = series_reads
    system, plant = read.system, read.plant
    at = REFERENCE.replace(year=2027, month=1, day=5, hour=6, minute=0)
    monkeypatch.setattr(timezone, "now", lambda: at - 2 * DAY)
    enrol_capacity(plant, system.admin, at - 3 * DAY, (Row(1, HISTORY_FROM, 50, 60.0, 20),))
    record = save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="inverter",
        title="Stations 4-7",
        notes="Private crew note",
        starts_at=midnight(date(2027, 1, 3)),
        ends_at=None,
        effect="stations_out",
        stations_out=[4, 5, 6, 7],
        available_dc_mw=None,
    )
    monkeypatch.setattr(timezone, "now", lambda: at)
    offset = (at.date() + DAY - NOW.date()).days
    tomorrow_issue = pinned(read.issue(offset, issued_at=at), record)
    save_forecast_schedule(system, ["ops@example.test"])
    delivery = NotificationDelivery.objects.get(pk=enqueue_due(at)[-1])
    for language, expected, forbidden in (
        (
            "en",
            "Inverter stations 4\u20137 out since 3 Jan 2027, counted as out for tomorrow. "
            "Still out?",
            ("In service:", "Private crew note"),
        ),
        (
            "tr",
            "4\u20137 numaral\u0131 inverter istasyonlar\u0131 3 Ocak 2027 tarihinden beri "
            "devre d\u0131\u015f\u0131; "
            "yar\u0131n\u0131n tahmininde de devre d\u0131\u015f\u0131 say\u0131l\u0131yor. "
            "H\u00e2l\u00e2 devre d\u0131\u015f\u0131 m\u0131?",
            ("Devrede:", "Private crew note"),
        ),
    ):
        delivery.language = language
        delivery.prepared_message = None
        delivery.save(update_fields=("language", "prepared_message"))
        prepare_delivery(delivery, at)
        message = build_message(delivery)
        html = unescape(str(message.alternatives[0][0])).replace("\xa0", " ")
        for body in (message.body, html):
            assert body.count(expected) == 1
            for unwanted in forbidden:
                assert unwanted not in body

    # A new loss invalidates the basis until the day can be recalculated.
    from pyracast.method_forecasts.assumed_state import assumed_state_for_issue

    whole = assumed_state_for_issue(pinned(tomorrow_issue))
    assert whole
    delivery.language = "en"
    delivery.prepared_message = None
    delivery.save(update_fields=("language", "prepared_message"))
    prepare_delivery(delivery, at)
    msg_in = build_message(delivery)
    assert "Inverter stations 4\u20137 out since 3 Jan 2027. Still out?" in msg_in.body
    assert "counted as out for tomorrow" not in msg_in.body
    delivery = NotificationDelivery.objects.get(pk=delivery.pk)
    assert delivery.prepared_message
    # A previously composed email still explains the original basis.
    frozen_context = {
        **delivery.prepared_message["report_context"],
        "assumed_state": whole.as_dict(),
    }
    msg_in = render_message(delivery, frozen_context, prepared_at=at, stale=False)
    expected_in = (
        "Inverter stations 4\u20137 out since 3 Jan 2027, not counted as out for tomorrow. "
        "Still out?"
    )
    for body in (msg_in.body, unescape(str(msg_in.alternatives[0][0])).replace("\xa0", " ")):
        assert body.count(expected_in) == 1

    # A mail frozen before the release (without stations_out) still refreshes cleanly and leaves.
    from pyracast.notifications.preparation import _drop_questions_just_answered

    delivery = NotificationDelivery.objects.get(pk=delivery.pk)
    assert delivery.prepared_message is not None
    pre_release = dict(delivery.prepared_message)
    ctx = dict(pre_release["report_context"])
    ctx["open_losses"] = [
        {k: v for k, v in item.items() if k != "stations_out"} for item in ctx["open_losses"]
    ]
    pre_release["report_context"] = ctx
    delivery.prepared_message = pre_release
    delivery.save(update_fields=("prepared_message",))
    assert _drop_questions_just_answered(delivery, at) is True
    in_flight = build_message(delivery)
    assert "Tomorrow" in in_flight.body

    # Invalid stored stations_out fails decoding; legacy RAN_OVER without stations_out falls back.
    from pyracast.incidents.models import OutageEffect
    from pyracast.incidents.open_losses import OpenLossPrompt, decode_optional_day
    from pyracast.notifications.presentation import open_loss_prompts
    from pyracast.notifications.rendering import ForecastMail, format_open_loss_prompt
    from pyracast.plants.display_units import display_units_for
    from pyracast.plants.models import LicenceKind

    with pytest.raises(ValueError, match="stations_out"):
        open_loss_prompts(
            [
                {
                    "effect": "stations_out",
                    "since": "2027-01-03",
                    "question": "still_so",
                    "panels_mwp": None,
                    "stations_out_count": 1,
                    "stations_out": [True],
                }
            ]
        )
    for stored, error in ((20270103, TypeError), ("3 Jan 2027", ValueError)):
        with pytest.raises(error, match="stored calendar day"):
            decode_optional_day(stored)
    units = display_units_for(60.0, LicenceKind.LICENSED)
    links = ForecastMail(footer="", plant_url="", outages_url="https://example.test/outages/")
    ended_at_midnight = OpenLossPrompt(
        effect=OutageEffect.PLANT_STOPPED,
        since=date(2027, 1, 3),
        question=OpenLossQuestionKind.RAN_OVER,
        stated_end=datetime(2027, 1, 3, 21, tzinfo=UTC),
    )
    assert format_open_loss_prompt((ended_at_midnight,), units, links, timezone="Europe/Istanbul")[
        "loss_lines"
    ] == ["The plant counts as running again from today. Still stopped?"]
    with pytest.raises(ValueError, match="lacks the stated end"):
        format_open_loss_prompt((ended_at_midnight,), units, links)
    reopened = OpenLossPrompt(
        effect=OutageEffect.PLANT_STOPPED,
        since=date(2027, 1, 3),
        question=OpenLossQuestionKind.REOPENED,
        stated_end=datetime(2027, 1, 3, 9, tzinfo=UTC),
    )
    assert format_open_loss_prompt((reopened,), units, links, timezone="Europe/Istanbul")[
        "loss_lines"
    ] == [
        "The plant did not produce after its stated end, 3\xa0Jan\xa02027 12:00. "
        "The outage counts as going on. When will it end?"
    ]
    without_stations = OpenLossPrompt(
        effect=OutageEffect.STATIONS_OUT,
        since=date(2027, 1, 3),
        question=OpenLossQuestionKind.RAN_OVER,
    )
    with pytest.raises(ValueError, match="Invalid ran-over"):
        format_open_loss_prompt((without_stations,), units, links)
    legacy_ran_over = format_open_loss_prompt(
        (
            OpenLossPrompt(
                effect=OutageEffect.STATIONS_OUT,
                since=date(2027, 1, 3),
                question=OpenLossQuestionKind.RAN_OVER,
                stations_out_count=2,
            ),
        ),
        units,
        links,
    )
    assert legacy_ran_over["loss_lines"] == [
        "2 inverter stations count as in service again from today. Still out?"
    ]


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_sites_list_marks_open_questions_without_per_plant_queries(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.plants.capacity import Values
    from pyracast.plants.operations import create_plant
    from pyracast.plants.parameters import PlantParameters
    from pyracast.regions.operations import submit_region
    from tests.support.approvals import approve_region
    from tests.support.outage_cards import outage_card

    read = series_reads
    system, plant = read.system, read.plant
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    read.client.force_login(system.member)
    url = f"/api/tenants/{system.tenant.pk}/sites/"

    from pyracast.incidents.open_losses import site_questions

    assert site_questions([], NOW, administrator=True) == {}

    # Healthy plant has no open question.
    initial = read.client.get(url)
    assert initial.status_code == 200
    assert initial.json()["results"][0]["open_question"] is None

    # Midnight-ended station job triggers RAN_OVER; superseded midnight-ended stop stays quiet.
    enrol_capacity(plant, system.admin, NOW - 2 * DAY, (Row(1, HISTORY_FROM, 50, 60.0, 20),))
    monkeypatch.setattr(timezone, "now", lambda: NOW - 2 * DAY)
    ended_stop = save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="maintenance",
        title="Stop",
        notes="",
        starts_at=midnight(NOW.date() - DAY),
        ends_at=midnight(NOW.date()),
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    later_stop = save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="maintenance",
        title="Still stopped",
        notes="",
        starts_at=midnight(NOW.date()),
        ends_at=midnight(NOW.date() + DAY),
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    assert read.client.get(url).json()["results"][0]["open_question"] is None
    for row in (ended_stop, later_stop):
        finish_incident(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            incident_id=row.pk,
            expected_revision=row.revision,
            cancel=True,
        )
    monkeypatch.setattr(timezone, "now", lambda: NOW - 2 * DAY)
    ended_job = save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="maintenance",
        title="Stations",
        notes="",
        starts_at=midnight(NOW.date() - DAY),
        ends_at=midnight(NOW.date()),
        effect="stations_out",
        stations_out=[4],
        available_dc_mw=None,
    )
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    assert read.client.get(url).json()["results"][0]["open_question"] == {
        "kind": "ran_over",
        "id": ended_job.pk,
        "effect": "stations_out",
    }
    finish_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=ended_job.pk,
        expected_revision=ended_job.revision,
        cancel=True,
    )

    # Open station loss recorded yesterday triggers open_question until answered (resting).
    monkeypatch.setattr(timezone, "now", lambda: NOW - DAY)
    opened = loss(system, plant, NOW.date() - DAY, station=4)
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    assert read.client.get(url).json()["results"][0]["open_question"] == {
        "kind": "still_so",
        "id": opened.pk,
        "effect": "stations_out",
    }
    record_open_loss_answer(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=opened.pk,
        expected_revision=1,
        question=OpenLossQuestionKind.STILL_SO,
        previous_answer_id=None,
    )
    assert read.client.get(url).json()["results"][0]["open_question"] is None

    # Pending outage candidate also triggers open_question.
    outage_card(
        plant,
        (
            midnight(NOW.date() - DAY) + timedelta(hours=10),
            midnight(NOW.date() - DAY) + timedelta(hours=14),
        ),
    )
    assert read.client.get(url).json()["results"][0]["open_question"] is not None

    # Query count stays scale-invariant across many plants with open losses.
    added = 0

    def seed(count: int) -> None:
        nonlocal added
        for _ in range(count):
            added += 1
            region = submit_region(
                Member(system.member),
                system.tenant.pk,
                name=f"Scale Plant {added}",
                latitude=39.1 + added / 100,
                longitude=32.5,
            )
            extra = create_plant(
                Member(system.member),
                system.tenant.pk,
                region.pk,
                PlantParameters(name=region.name, production_start=HISTORY_FROM),
                Values(50.0, 60.0),
            )
            approve_region(
                system.admin,
                region.pk,
                NOW - 2 * DAY,
                verified_market_code=None,
            )
            enrol_capacity(
                extra, system.admin, NOW - 2 * DAY, (Row(1, HISTORY_FROM, 50, 60.0, 20),)
            )
            monkeypatch.setattr(timezone, "now", lambda: NOW - DAY)
            save_incident(
                Member(system.member),
                system.tenant.pk,
                region.pk,
                extra.pk,
                kind="inverter",
                title="Out",
                notes="",
                starts_at=midnight(NOW.date() - DAY),
                ends_at=None,
                effect="stations_out",
                stations_out=[4],
                available_dc_mw=None,
            )
            monkeypatch.setattr(timezone, "now", lambda: NOW)

    def read_sites() -> None:
        response = read.client.get(url)
        assert response.status_code == 200
        rows = response.json()["results"]
        assert len(rows) == 1 + added
        assert all(row["open_question"] is not None for row in rows)

    assert_scale_invariant(seed, read_sites, small=2, large=20)


def test_station_basis_matches_counted_station_ids_not_start_day_and_count(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.incidents.models import OutageEffect
    from pyracast.incidents.open_losses import OpenLossPrompt
    from pyracast.method_forecasts.assumed_state import AssumedState, CountedLoss
    from pyracast.notifications.rendering import ForecastMail, format_open_loss_prompt
    from pyracast.plants.display_units import display_units_for
    from pyracast.plants.models import LicenceKind

    read = series_reads
    system, plant = read.system, read.plant
    at = REFERENCE.replace(year=2027, month=1, day=5, hour=6, minute=0)
    monkeypatch.setattr(timezone, "now", lambda: at - 2 * DAY)
    enrol_capacity(plant, system.admin, at - 3 * DAY, (Row(1, HISTORY_FROM, 50, 60.0, 20),))
    # Forecast counts only station 4 (started 3 Jan); station 17 (same start day!) is logged later,
    # and station 4 is answered in the morning so only station 17 is asked.
    counted_4 = loss(system, plant, date(2027, 1, 3), station=4)
    offset = (at.date() + DAY - NOW.date()).days
    from pyracast.method_forecasts.assumed_state import assumed_state_for_issue

    original = assumed_state_for_issue(pinned(read.issue(offset, issued_at=at), counted_4))
    assert original
    late_17 = loss(system, plant, date(2027, 1, 3), station=17)
    monkeypatch.setattr(timezone, "now", lambda: at)
    record_open_loss_answer(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=counted_4.pk,
        expected_revision=counted_4.revision,
        question=OpenLossQuestionKind.STILL_SO,
        previous_answer_id=None,
    )
    assert late_17.pk != counted_4.pk

    save_forecast_schedule(system, ["ops@example.test"])
    delivery = NotificationDelivery.objects.get(pk=enqueue_due(at)[-1])
    for language, expected_prompt, expected_summary in (
        (
            "en",
            "Inverter station 17 out since 3 Jan 2027, not counted as out for tomorrow. Still out?",
            "In service: 19/20 stations, 57 MWp (since 3 January)",
        ),
        (
            "tr",
            "17 numaral\u0131 inverter istasyonu 3 Ocak 2027 tarihinden beri "
            "devre d\u0131\u015f\u0131; yar\u0131n\u0131n tahmininde devrede "
            "say\u0131l\u0131yor. H\u00e2l\u00e2 devre d\u0131\u015f\u0131 m\u0131?",
            "Devrede: 19/20 istasyon, 57 MWp (3 Ocak tarihinden beri)",
        ),
    ):
        delivery.language = language
        delivery.prepared_message = None
        delivery.save(update_fields=("language", "prepared_message"))
        prepare_delivery(delivery, at)
        fresh = build_message(delivery)
        assert "17" in fresh.body
        assert expected_prompt not in fresh.body
        assert expected_summary not in fresh.body
        delivery = NotificationDelivery.objects.get(pk=delivery.pk)
        assert delivery.prepared_message
        frozen_context = {
            **delivery.prepared_message["report_context"],
            "assumed_state": original.as_dict(),
        }
        message = render_message(delivery, frozen_context, prepared_at=at, stale=False)
        html = unescape(str(message.alternatives[0][0])).replace("\xa0", " ")
        for body in (message.body, html):
            assert expected_prompt in body
            assert expected_summary in body

    # Older records without station numbers and partial overlaps say nothing about tomorrow
    # and never hide the summary line.
    old_state = AssumedState(
        stations_in_service=19,
        station_count=20,
        panels_mwp=57.0,
        whole_plant=False,
        since=date(2027, 1, 3),
        losses=(CountedLoss(date(2027, 1, 3), 1, None),),
    )
    prompt_17 = OpenLossPrompt(
        effect=OutageEffect.STATIONS_OUT,
        since=date(2027, 1, 3),
        question=OpenLossQuestionKind.STILL_SO,
        stations_out_count=1,
        stations_out=(17,),
    )
    assert old_state.counts_loss(prompt_17) is None
    assert not old_state.asked_about_in_full((prompt_17,))
    mixed_state = AssumedState(
        stations_in_service=19,
        station_count=20,
        panels_mwp=57.0,
        whole_plant=False,
        since=date(2027, 1, 3),
        losses=(CountedLoss(date(2027, 1, 3), 1, None, (4,)),),
    )
    prompt_4_5 = OpenLossPrompt(
        effect=OutageEffect.STATIONS_OUT,
        since=date(2027, 1, 3),
        question=OpenLossQuestionKind.STILL_SO,
        stations_out_count=2,
        stations_out=(4, 5),
    )
    assert mixed_state.counts_loss(prompt_4_5) is None
    assert not mixed_state.asked_about_in_full((prompt_4_5,))
    rendered_mixed = format_open_loss_prompt(
        (prompt_4_5,),
        display_units_for(60.0, LicenceKind.LICENSED),
        ForecastMail(footer="", plant_url="", outages_url="https://example.test/outages/"),
        tomorrow_state=mixed_state,
    )
    assert rendered_mixed["text_loss_lines"] == [
        "Inverter stations 4, 5 out since 3 Jan 2027. Still out?"
    ]


def test_station_loss_recorded_today_asks_tomorrow_across_page_list_and_mail(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = series_reads
    system, plant = read.system, read.plant
    enrol_capacity(plant, system.admin, NOW - 2 * DAY, (Row(1, HISTORY_FROM, 50, 60.0, 20),))
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    read.client.force_login(system.member)
    opened = loss(system, plant, NOW.date(), station=4)
    sites_url = f"/api/tenants/{system.tenant.pk}/sites/"

    for params in ({}, {"scope": "open_loss"}):
        [row] = read.read("outages", **params)["results"]
        assert row["id"] == opened.pk
        assert row["open_loss_question"] is None
        assert row["open_loss_next_ask_on"] == (NOW.date() + DAY).isoformat()
    assert read.client.get(sites_url).json()["results"][0]["open_question"] is None
    assert open_loss_prompts_known_at(plant.pk, NOW, ZONE) == ()
    stale = read.client.post(
        read.path(f"outages/{opened.pk}/still-open"),
        {"expected_revision": 1, "question": "still_so"},
        content_type="application/json",
    )
    assert stale.status_code == 409

    tomorrow = NOW + DAY
    monkeypatch.setattr(timezone, "now", lambda: tomorrow)
    for params in ({}, {"scope": "open_loss"}):
        [row] = read.read("outages", **params)["results"]
        assert row["open_loss_question"] == "still_so"
        assert row["open_loss_next_ask_on"] is None
    assert read.client.get(sites_url).json()["results"][0]["open_question"] is not None
    assert [prompt.question for prompt in open_loss_prompts_known_at(plant.pk, tomorrow, ZONE)] == [
        OpenLossQuestionKind.STILL_SO
    ]


def test_member_plant_list_marks_only_pending_candidates_not_loss_questions(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:

    read = series_reads
    system, plant = read.system, read.plant
    enrol_capacity(plant, system.admin, NOW - 2 * DAY, (Row(1, HISTORY_FROM, 50, 60.0, 20),))
    monkeypatch.setattr(timezone, "now", lambda: NOW - DAY)
    loss(system, plant, NOW.date() - DAY, station=4)
    latest = loss(system, plant, NOW.date() - DAY, station=5)
    loss(system, plant, NOW.date() - 2 * DAY, station=6)
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    outage_card(plant, (NOW - DAY, NOW - timedelta(hours=1)), kind="persistent_derating")
    outage_card(plant, (NOW - 8 * DAY, NOW - 7 * DAY))

    viewer = User.objects.create_user("plant-viewer")
    Membership.objects.create(user=viewer, tenant=system.tenant, role=WorkspaceRole.VIEWER)
    viewer_client = Client()
    viewer_client.force_login(viewer)
    read.client.force_login(system.member)
    operator_client, visit = operator_in_visit(system.tenant)
    url = f"/api/tenants/{system.tenant.pk}/sites/"

    admin_rows = read.client.get(url).json()["results"]
    viewer_rows = viewer_client.get(url).json()["results"]
    support_rows = operator_client.get(url, headers=support_headers(operator_client, visit)).json()[
        "results"
    ]

    assert (
        admin_rows[0]["open_question"]
        == support_rows[0]["open_question"]
        == {"kind": "still_so", "id": latest.pk, "effect": "stations_out"}
    )
    assert viewer_rows[0]["open_question"] is None

    first = outage_card(plant, (NOW - 3 * DAY, NOW - 2 * DAY))
    second = outage_card(plant, (NOW - 3 * DAY, NOW - DAY))
    outage_card(plant, (NOW - 4 * DAY, NOW - DAY))
    target = {"kind": "candidate", "id": second.pk, "effect": None}
    assert read.client.get(url).json()["results"][0]["open_question"] == target
    assert viewer_client.get(url).json()["results"][0]["open_question"] == target

    def reject() -> int:
        return int(
            operator_client.post(
                read.path(f"outage-candidates/{second.pk}/reject"),
                {"expected_revision": 1, "reason": ""},
                content_type="application/json",
                headers=support_headers(operator_client, visit),
            ).status_code
        )

    assert reject() == 403
    editing_on(operator_client, visit)
    assert reject() == 200
    assert read.client.get(url).json()["results"][0]["open_question"] == {**target, "id": first.pk}
