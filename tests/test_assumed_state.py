from datetime import date, datetime, timedelta
from html import unescape
from typing import Any, cast
from uuid import uuid4

import pytest
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.change_requests.operations import submit_incident
from pyracast.errors import DomainError, ErrorCode
from pyracast.incidents.capacity_in_service import dated_facts_in_service, partial_outages
from pyracast.incidents.evidence import pinned_incidents
from pyracast.incidents.models import PlantIncident
from pyracast.incidents.operations import finish_incident, save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.assemble import facts_digest
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.notifications.mail import render_message
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.notifications.preparation import compose
from pyracast.plants.capacity import Row, capacity_rows
from pyracast.plants.models import MethodIssue, Plant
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


def pinned(row: MethodIssue, *records: PlantIncident) -> MethodIssue:
    ids = [record.revisions.get(revision=record.revision).pk for record in records]
    partial = partial_outages(pinned_incidents(row.plant_id, ids))
    assert row.configuration
    facts = dated_facts_in_service(
        capacity_rows(row.capacity), partial, ZONE, row.configuration.measurement_basis
    )
    return stored_again(
        row,
        inputs={
            "site": {"timezone": ZONE},
            "incident_revision_ids": ids,
            "facts_sha256": facts_digest(facts),
        },
    )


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
    assert cast(list[dict[str, Any]], context["days"])[1]["assumed_state"] == expected
    assert context["open_losses"] == [
        {
            "effect": "reduced_capacity",
            "since": "2026-12-07",
            "question": "still_so",
            "panels_mwp": 122.0,
            "stations_out_count": None,
            "expected_return_on": None,
        }
    ]
    for language, prompt in (
        (
            "en",
            "Since 7 Dec 2026, 122 MWp of panel capacity in service counted. Still so?",
        ),
        (
            "tr",
            "7 Aral\u0131k 2026 itibar\u0131yla 122 MWp panel gücü devrede say\u0131l\u0131yor. "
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
            "expected_return_on": None,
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
    assert cast(list[dict[str, Any]], context["days"])[1]["assumed_state"] == state
    for language, prompt in (
        (
            "en",
            "Since 3 Jan 2027, 1 inverter station out counted. Still so?",
        ),
        (
            "tr",
            "3 Ocak 2027 itibar\u0131yla 1 inverter istasyonu devre d\u0131ş\u0131 "
            "say\u0131l\u0131yor. Hâlâ böyle mi?",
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
    assert after["assumed_state"] == before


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
        assert cast(list[dict[str, Any]], context["days"])[1]["assumed_state"] is None
        message = render_message(delivery, context, prepared_at=NOW, stale=False)
        assert message.attachments
        assert "Assumes:" not in message.body
        assert "assumption unavailable" not in message.body
        assert caplog.text.count("forecast_read_fault") == 1
        assert f"record=method_issue:{row.pk}" in caplog.text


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
    from pyracast.forecasts.faults import DamagedStoredDataError
    from pyracast.method_forecasts.assumed_state import assumed_state_for_issue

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
    assert cast(list[dict[str, Any]], context["days"])[1]["assumed_state"] is None
    assert context["open_losses"] == []
    message = render_message(delivery, context, prepared_at=NOW, stale=False)
    for body in (message.body, str(message.alternatives[0][0])):
        assert "Assumes:" not in body
        assert "/outages/" not in body


def test_current_and_historical_outages_disagree_only_after_the_return_is_known(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.incidents.evidence import current_incident_revision_ids, select_incidents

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
    assert current_incident_revision_ids(plant.pk, start, start + DAY) == ()
    assert select_incidents(plant.pk, start, start + DAY, NOW + MINUTE) == ()
    before = select_incidents(plant.pk, start, start + DAY, NOW)
    assert [row.incident_id for row in before] == [record.pk for record in records]
