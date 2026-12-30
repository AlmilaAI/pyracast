from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from io import BytesIO
from uuid import UUID, uuid4

import pytest
from django.contrib.auth.models import User
from django.db import connections
from django.template.loader import render_to_string
from django.test import override_settings
from django.utils import timezone
from openpyxl import load_workbook

from pyracast.accounts.authorization import Member, Platform
from pyracast.errors import ConflictError, DomainError
from pyracast.incidents.evidence import IncidentEvidence
from pyracast.incidents.models import OutageEffect, PlantIncident
from pyracast.incidents.operations import finish_incident, save_incident
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.as_issued_reads import SpanTruth
from pyracast.outreach import comparisons, evidence, operations, queue
from pyracast.outreach.comparisons import compare_plant, drop_unused_comparisons
from pyracast.outreach.figures import LeftOut, Origin, PowerOut, Reason
from pyracast.outreach.models import (
    Comparison,
    Contact,
    HeldBack,
    OutreachKind,
    OutreachMail,
    OutreachStatus,
)
from pyracast.outreach.people import Person, team
from pyracast.outreach.statement import verdict_text
from pyracast.plants.capacity import Row, plant_capacity
from pyracast.plants.measurements import MeterHoursBySource
from pyracast.plants.models import MethodIssue, PlantConfiguration
from tests.support.compared_month import (
    DAYS,
    OCTOBER,
    ComparedPlant,
    energies,
    output,
    planned_plant,
    recalculated_plant,
    team_member,
)
from tests.support.domain import NOW
from tests.support.forecast_deletion import remove_estimates
from tests.support.invariants import stored_again
from tests.support.outreach import (
    CONNECTED,
    Mailbox,
    add_contact,
    as_to,
    firm_with_team,
    plan,
    platform_operator,
    seen,
    sender,
)
from tests.support.pinned_losses import pinned
from tests.support.plant_operations import replace_capacity_rows
from tests.support.series_reads import SeriesReads
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)
LEAVES = NOW + timedelta(minutes=10)
MESSAGE = "Merhaba,\n\nSaat saat karşılaştırdım."  # noqa: RUF001 -- Turkish copy.


@pytest.fixture(autouse=True)
def october_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    Mailbox.reset()
    monkeypatch.setattr(evidence, "FIRST_MONTH", OCTOBER)
    monkeypatch.setattr(timezone, "now", lambda: NOW)


def freeze(plant: ComparedPlant) -> Comparison:
    compared = compare_plant(plant.read.plant, NOW)
    return compared.freeze(compared.figures.month)


def write(
    plant: ComparedPlant,
    people: list[Person],
    comparison: Comparison | None = None,
    kind: OutreachKind = OutreachKind.COMPARISON,
    submission: UUID | None = None,
) -> UUID:
    return operations.write_drafts(
        Platform(operator_of_the_test()),
        submission or uuid4(),
        as_to(people),
        "Örnek GES: Ekim 2026",
        MESSAGE,
        kind=kind,
        closing="Tabloyu göndereyim mi?",
        comparison=comparison or freeze(plant),
    )


def operator_of_the_test() -> User:
    return User.objects.filter(username="deniz").first() or platform_operator()


def partial_outage(
    read: SeriesReads, day: date, *, days: int = 1, left_mwp: float = 50
) -> PlantIncident:
    start, _ = local_day_bounds(day, "Europe/Istanbul")
    return save_incident(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind="grid",
        title="Less capacity",
        notes="",
        starts_at=start,
        ends_at=start + timedelta(days=days),
        effect=OutageEffect.REDUCED_CAPACITY,
        stations_out=[],
        available_dc_mw=left_mwp,
    )


def estimate_of(read: SeriesReads, day: date) -> MethodIssue:
    return MethodIssue.objects.get(plant=read.plant, target_date=day)


def outsider_of(plant: ComparedPlant) -> Person:
    add_contact(operator_of_the_test(), plant.firm, "mehmet@firma.example")
    (contact,) = plant.firm.contacts()
    return Person(plant.firm, "Mehmet Demir", contact.address, refused=False, contact=contact)


def private(plant: ComparedPlant) -> Comparison:
    comparison = freeze(plant)
    comparison.public = False
    return comparison


def shown(error: Decimal) -> str:
    return f"{error.quantize(Decimal('0.01'), ROUND_HALF_UP)} MWh".replace(".", ",")


@override_settings(**CONNECTED)
def test_mail_table_and_record_say_the_same_and_no_correction_changes_them(
    series_reads: SeriesReads,
) -> None:
    missing = DAYS[4]
    plant = recalculated_plant(series_reads, without_output=[missing])
    pinned(estimate_of(series_reads, DAYS[7]), partial_outage(series_reads, DAYS[7]))
    compared = compare_plant(series_reads.plant, NOW)
    month = compared.figures.month
    assert (month.reason, month.origin, month.percent) == (Reason.STOPPED, Origin.RECALCULATED, 25)
    assert (month.days, month.counted_days) == (31, 30)
    assert month.largest_gap == (LeftOut.NO_PRODUCTION, 1)
    assert month.later_outages == (DAYS[7],)
    assert compared.public

    operator = platform_operator()
    sender(operator)
    user = team_member(plant)
    submission = write(plant, team(plant.firm))
    row = OutreachMail.objects.get()
    assert row.comparison is not None
    frozen = (row.comparison.statement, bytes(row.comparison.table))
    planned = plan(operator, submission, NOW)

    hours = load_workbook(BytesIO(frozen[1]))["Saatler"]
    rows = list(hours.iter_rows(min_row=2, values_only=True))
    errors = [(Decimal(str(r[4])), Decimal(str(r[5]))) for r in rows if r[4] is not None]
    assert len(rows) == len(month.hours)
    assert len(errors) == len(month.counted)
    assert {(str(r[0])[:10], r[7]) for r in rows if r[7] is not None} == {("2026-10-08", 42)}
    plan_error = sum((error for error, _ in errors), Decimal()) / len(errors)
    our_error = sum((error for _, error in errors), Decimal()) / len(errors)
    text = OutreachMail.objects.get().text
    assert f"KGÜP: {shown(plan_error)}" in text
    assert f"Model tahmini: {shown(our_error)}" in text
    assert "8 Ekim" in text
    assert text.index("Saat saat") < text.index("KGÜP") < text.index("Tabloyu göndereyim")
    block = frozen[0]["blocks"][0]
    assert (block["plan"], block["ours"]) == (shown(plan_error), shown(our_error))

    plant.measure(DAYS[0], energies(-3), minute=30)
    again = compare_plant(series_reads.plant, NOW).figures
    assert again.month.errors != month.errors
    queue.send_outreach_mail(planned[0].pk, LEAVES)
    (sent,) = Mailbox.sent
    assert (sent.to, sent.attachments) == ([user.email], [])
    assert shown(our_error) in str(sent.body)
    stored = Comparison.objects.get()
    assert (stored.statement, bytes(stored.table)) == frozen


@override_settings(**CONNECTED)
def test_the_table_goes_once_as_the_file_that_was_frozen(series_reads: SeriesReads) -> None:
    plant = recalculated_plant(series_reads)
    operator = platform_operator()
    sender(operator)
    team_member(plant)
    comparison = freeze(plant)
    first = write(plant, team(plant.firm), comparison, OutreachKind.TABLE)
    (planned,) = plan(operator, first, NOW)
    queue.send_outreach_mail(planned.pk, LEAVES)
    (sent,) = Mailbox.sent
    ((name, content, _type),) = sent.attachments
    assert name.endswith("-2026-10-2026-10.xlsx")
    assert content == bytes(Comparison.objects.get().table)
    assert "KGÜP" not in str(sent.body)

    twice = write(plant, team(plant.firm), Comparison.objects.get(), OutreachKind.TABLE)
    with pytest.raises(DomainError, match="got this comparison before"):
        plan(operator, twice, NOW)


def test_a_round_of_an_older_method_keeps_a_live_month_from_becoming_an_estimate(
    series_reads: SeriesReads,
) -> None:
    plant = planned_plant(series_reads)
    plant.issue(OCTOBER, energies(3))
    stored_again(MethodIssue.objects.get(plant=series_reads.plant), version="open-blend-v6")
    plant.recalculate(DAYS[1], energies())
    plant.measure(DAYS[1], energies())
    month = compare_plant(series_reads.plant, NOW).figures.month
    assert month.origin == Origin.ISSUED
    assert not month.counted
    assert {hour.day for hour in month.hours if hour.forecast is not None} == {OCTOBER}


def test_an_issued_month_counts_the_last_forecast_of_the_day_before_filing(
    series_reads: SeriesReads,
) -> None:
    plant = planned_plant(series_reads)
    missing = DAYS[9]
    for day in DAYS:
        plant.measure(day, energies())
        plant.issue(
            day,
            energies(3),
            clock=time(10) if day == missing else time(8),
            days_before=2 if day == missing else 1,
        )
    plant.issue(DAYS[0], energies(), clock=(NOW.replace(hour=14, minute=0)).time())
    figures = compare_plant(series_reads.plant, NOW).figures
    month = figures.month
    assert (month.origin, month.reason, month.percent) == (Origin.ISSUED, None, 27)
    assert (month.days, month.counted_days) == (31, 30)
    assert month.largest_gap == (LeftOut.NO_FORECAST, 1)
    assert all(hour.forecast == hour.production for hour in month.counted if hour.day == DAYS[0])
    assert all(hour.issued_at is not None for hour in month.counted)
    table = load_workbook(BytesIO(bytes(freeze(plant).table)))["Saatler"]
    assert table["G1"].value == "Hesaba katılmadı"  # noqa: RUF001


@pytest.mark.parametrize(
    ("hours", "days"),
    [
        pytest.param(2, 31, id="two hours"),
        pytest.param(1, 31, id="one hour, which reads as 41 minutes here"),
        pytest.param(1, 8, id="a clock that changed inside the month"),
    ],
)
def test_output_that_comes_late_is_no_comparison(
    series_reads: SeriesReads, hours: int, days: int
) -> None:
    plant = planned_plant(series_reads)
    late = {hour + hours: value for hour, value in energies().items()}
    for day in DAYS:
        plant.recalculate(day, energies(3))
        plant.measure(day, late if day in DAYS[:days] else energies())
    figures = compare_plant(series_reads.plant, NOW).figures
    assert figures.month.reason == Reason.CLOCK
    assert not figures.month.may_be_sent(to_a_user=True)


def test_only_the_firms_own_plant_and_its_own_team(series_reads: SeriesReads) -> None:
    plant = recalculated_plant(series_reads)
    team_member(plant)
    other, _user = firm_with_team("Başka Enerji")
    with pytest.raises(DomainError, match="not one of the company's"):
        write(plant, team(other))
    outsider = [outsider_of(plant)]
    with pytest.raises(DomainError, match="not public"):
        write(plant, outsider, private(plant))
    assert not Comparison.objects.exists()
    write(plant, outsider)
    assert OutreachMail.objects.get().comparison is not None


@override_settings(**CONNECTED)
def test_a_plant_that_left_the_company_keeps_its_figures_here(series_reads: SeriesReads) -> None:
    plant = recalculated_plant(series_reads)
    operator = platform_operator()
    sender(operator)
    team_member(plant)
    (planned,) = plan(operator, write(plant, team(plant.firm)), NOW)
    Comparison.objects.update(plant=None)
    queue.send_outreach_mail(planned.pk, LEAVES)
    planned.refresh_from_db()
    assert (planned.status, planned.held_back) == ("draft", "plant_gone")
    assert Mailbox.sent == []


@pytest.mark.parametrize("again", [False, True], ids=["empty", "calculated again"])
@override_settings(**CONNECTED)
def test_a_comparison_is_stale_once_a_day_of_it_was_deleted(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch, *, again: bool
) -> None:
    plant = recalculated_plant(series_reads)
    operator = operator_of_the_test()
    sender(operator)
    team_member(plant)
    own = write(plant, team(plant.firm))
    draft, table = (
        write(plant, team(plant.firm), kind=kind)
        for kind in (OutreachKind.OWN_TEXT, OutreachKind.TABLE)
    )
    (planned,) = plan(operator, own, NOW)

    remove_estimates(
        series_reads.plant, DAYS[4], DAYS[4], by=operator, now=NOW + timedelta(minutes=1)
    )
    if again:
        monkeypatch.setattr(comparisons, "days_without_their_forecast", lambda *_span: frozenset())

    queue.send_outreach_mail(planned.pk, LEAVES)
    planned.refresh_from_db()
    assert (planned.status, planned.held_back) == ("draft", "days_deleted")
    for submission in (draft, table):
        with pytest.raises(DomainError, match="forecasts of days in this comparison were deleted"):
            plan(operator, submission, NOW)
    assert Mailbox.sent == []


def test_an_outage_is_named_only_where_the_estimate_counted_it(series_reads: SeriesReads) -> None:
    recalculated_plant(series_reads)

    def named() -> tuple[date, ...]:
        return compare_plant(series_reads.plant, NOW).figures.month.later_outages

    outage = partial_outage(series_reads, DAYS[7])
    assert named() == ()
    pinned(estimate_of(series_reads, DAYS[7]), outage)
    assert named() == (DAYS[7],)
    finish_incident(
        Member(series_reads.system.member),
        series_reads.system.tenant.pk,
        series_reads.system.region.pk,
        series_reads.plant.pk,
        incident_id=outage.pk,
        expected_revision=outage.revision,
        cancel=True,
    )
    assert named() == (DAYS[7],)


def test_a_small_part_out_all_month_is_named_and_no_stop(series_reads: SeriesReads) -> None:
    plant = recalculated_plant(series_reads)
    outage = partial_outage(series_reads, OCTOBER, days=31, left_mwp=83)
    pinned(estimate_of(series_reads, DAYS[7]), outage)
    month = compare_plant(series_reads.plant, NOW).figures.month
    assert (month.reason, month.stops) == (None, ())
    assert month.later_outages == (DAYS[7],)
    comparison = freeze(plant)
    assert "8 Ekim" in comparison.statement["blocks"][0]["later_outages"]
    sheet = load_workbook(BytesIO(bytes(comparison.table)))["Saatler"]
    title, *out = (row[0] for row in sheet.iter_rows(min_col=8, max_col=8, values_only=True))
    assert title == "Devre dışı panel gücü (MWp)"  # noqa: RUF001 -- Turkish copy.
    assert set(out) == {9}


@pytest.mark.parametrize(
    ("effect", "out", "what"),
    [
        (OutageEffect.PLANT_STOPPED, 92, "kurulu gücün en az %10’u durdu"),  # noqa: RUF001 -- Turkish copy.
        (OutageEffect.UNKNOWN, "Bilinmiyor", "büyüklüğü bilinmeyen bir kesinti"),
    ],
)
def test_a_stop_is_told_with_its_hours(
    series_reads: SeriesReads, effect: OutageEffect, out: object, what: str
) -> None:
    plant = recalculated_plant(series_reads)
    start, _ = local_day_bounds(DAYS[7], "Europe/Istanbul")
    save_incident(
        Member(series_reads.system.member),
        series_reads.system.tenant.pk,
        series_reads.system.region.pk,
        series_reads.plant.pk,
        kind="grid",
        title="Out",
        notes="",
        starts_at=start,
        ends_at=start + timedelta(days=1),
        effect=effect,
        stations_out=[],
        available_dc_mw=None,
    )
    month = compare_plant(series_reads.plant, NOW).figures.month
    stopped = sum(hour.day == DAYS[7] for hour in month.counted)
    assert (month.reason, len(month.stops)) == (Reason.STOPPED, stopped)
    told = f"{len(month.counted)} saatin {stopped} saatinde {what}"
    assert told in verdict_text(month)
    comparison = freeze(plant)
    block = comparison.statement["blocks"][0]
    assert told in block["title"]
    assert block["no_conclusion"]
    drawn = render_to_string("mail/comparison.html", {"comparison": comparison.statement})
    assert f'font-size:15px;">{block["ours"]}</td>' in drawn
    table = load_workbook(BytesIO(bytes(comparison.table)))["Saatler"]
    assert {row[7] for row in table.iter_rows(min_row=2, values_only=True)} == {None, out}


def test_without_a_capacity_row_the_clock_is_not_proven(series_reads: SeriesReads) -> None:
    recalculated_plant(series_reads)
    assert compare_plant(series_reads.plant, NOW).figures.month.reason is None
    first, *later = plant_capacity(series_reads.plant)[1]
    replace_capacity_rows(series_reads.plant, (replace(first, first_day=DAYS[1]), *later))
    month = compare_plant(series_reads.plant, NOW).figures.month
    assert month.reason == Reason.CLOCK
    assert not month.may_be_sent(to_a_user=True)


def test_one_public_reading_does_not_hide_a_settled_month(series_reads: SeriesReads) -> None:
    plant = recalculated_plant(series_reads, without_output=DAYS[1:])
    for day in DAYS:
        plant.measure(day, energies(), kind="settlement_injection")
    compared = compare_plant(series_reads.plant, NOW)
    assert not compared.public
    assert (compared.figures.month.reason, compared.figures.month.counted_days) == (None, 31)
    for day in DAYS[1:]:
        plant.measure(day, energies())
    assert compare_plant(series_reads.plant, NOW).public


@override_settings(**CONNECTED)
def test_private_output_follows_the_membership_not_the_address(series_reads: SeriesReads) -> None:
    plant = recalculated_plant(series_reads)
    operator = platform_operator()
    sender(operator)
    member = team_member(plant)
    contact = replace(outsider_of(plant), address=member.email)
    assert contact.contact is not None
    Contact.objects.filter(pk=contact.contact.pk).update(address=member.email)
    submission = write(plant, [contact], freeze(plant))
    with pytest.raises(ConflictError, match="other people"):
        write(plant, team(plant.firm), private(plant), submission=submission)

    (planned,) = plan(operator, submission, NOW)
    Comparison.objects.update(public=False)
    queue.send_outreach_mail(planned.pk, LEAVES)
    planned.refresh_from_db()
    assert (planned.status, planned.held_back, planned.held_back_detail) == (
        "draft",
        "not_of_the_firm",
        member.email,
    )
    assert Mailbox.sent == []
    with pytest.raises(DomainError, match="no longer belongs"):
        plan(operator, submission, NOW)


@override_settings(**CONNECTED)
@pytest.mark.parametrize("kind", [OutreachKind.COMPARISON, OutreachKind.TABLE])
def test_no_copy_of_private_output_leaves_the_team(
    series_reads: SeriesReads, kind: OutreachKind
) -> None:
    plant = recalculated_plant(series_reads)
    operator = platform_operator()
    sender(operator)
    team_member(plant)
    submission = write(plant, team(plant.firm), freeze(plant), kind)
    copy = operations.send_copy(Platform(operator), submission, seen(submission, NOW))
    assert copy is not None
    Comparison.objects.update(public=False)
    with pytest.raises(DomainError, match="not public"):
        operations.send_copy(Platform(operator), submission, seen(submission, NOW))
    queue.send_outreach_mail(copy.pk, LEAVES)
    copy.refresh_from_db()
    assert (copy.status, copy.held_back) == ("draft", "not_of_the_firm")
    (planned,) = plan(operator, submission, NOW)
    queue.send_outreach_mail(planned.pk, LEAVES)
    assert [message.to for message in Mailbox.sent] == [[planned.recipients.get().address]]


@override_settings(**CONNECTED)
def test_an_own_text_repeats_no_comparison(series_reads: SeriesReads) -> None:
    plant = recalculated_plant(series_reads)
    operator = platform_operator()
    sender(operator)
    team_member(plant)
    own, again, table = (
        write(plant, team(plant.firm), kind=kind)
        for kind in (OutreachKind.OWN_TEXT, OutreachKind.OWN_TEXT, OutreachKind.TABLE)
    )
    assert plan(operator, own, NOW)
    with pytest.raises(DomainError, match="got this comparison before"):
        plan(operator, again, NOW)
    assert plan(operator, table, NOW)


@override_settings(**CONNECTED)
def test_the_worker_stops_a_comparison_when_its_reader_became_staff_during_planning(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    plant = recalculated_plant(series_reads)
    operator = operator_of_the_test()
    sender(operator)
    reader = outsider_of(plant)
    submission = write(plant, [reader])

    def promote() -> None:
        try:
            User.objects.create_superuser("new-operator", reader.address)
        finally:
            connections.close_all()

    def validate_then_promote(mail: OutreachMail) -> list[str]:
        result = queue.invalid_recipients(mail)
        with ThreadPoolExecutor(max_workers=1) as threads:
            threads.submit(promote).result(timeout=5)
        return result

    monkeypatch.setattr(operations, "invalid_recipients", validate_then_promote)
    (mail,) = plan(operator, submission, NOW)
    queue.send_outreach_mail(mail.pk, LEAVES)
    mail.refresh_from_db()
    assert (mail.status, mail.held_back, mail.held_back_detail) == (
        OutreachStatus.DRAFT,
        HeldBack.NOT_OF_THE_FIRM,
        reader.address,
    )
    assert not Mailbox.sent


def test_without_output_there_is_nothing_to_count(series_reads: SeriesReads) -> None:
    planned_plant(series_reads)
    compared = compare_plant(series_reads.plant, NOW)
    assert not compared.public
    assert compared.figures.month.reason == Reason.MISSING
    assert not compared.figures.month.may_be_sent(to_a_user=True)


def test_a_comparison_leaves_with_its_last_draft(series_reads: SeriesReads) -> None:
    plant = recalculated_plant(series_reads)
    team_member(plant)
    submission = write(plant, team(plant.firm))
    assert drop_unused_comparisons(NOW, 10) == 0
    assert str(Comparison.objects.get()).startswith("Comparison ")
    operations.delete_drafts(Platform(operator_of_the_test()), submission)
    assert drop_unused_comparisons(NOW, 10) == 1


def test_a_reading_that_takes_too_long_asks_for_another_try(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(evidence, "READ_LIMIT", timedelta(milliseconds=1))
    monkeypatch.setattr(
        evidence,
        "span_truth",
        lambda *_args: series_reads.plant.__class__.objects.raw(
            "SELECT pg_sleep(1), * FROM plants_plant"
        )[0],
    )
    with pytest.raises(DomainError, match="took too long"):
        compare_plant(series_reads.plant, NOW)


def test_the_day_of_a_clock_change_keeps_each_daylight_hour_once() -> None:
    berlin = PlantConfiguration(timezone="Europe/Berlin", latitude=52.5, longitude=13.4)
    sunday = date(2026, 10, 25)
    start, end = local_day_bounds(sunday, berlin.timezone)
    hours = [start + timedelta(hours=index) for index in range((end - start) // timedelta(hours=1))]
    truth = SpanTruth(
        location=berlin,
        meters=MeterHoursBySource({hour: 1.0 for hour in hours}, {}),
        plans={sunday: dict.fromkeys(hours, 2.0)},
        outages={"provisional": (), "settlement": ()},
        curtailed=(),
        false_zeros={"provisional": (), "settlement": ()},
    )
    reading = evidence._Reading(truth, "provisional", {}, {}, {}, (), None)
    assert len(hours) == len(reading._readings(sunday, berlin.timezone)) == 25
    counted = list(reading._hours(sunday, None))
    starts = [hour.start for hour in counted]
    assert starts == sorted(set(starts))
    assert 10 <= len(starts) <= 12
    assert all(hour.plan == 2 and hour.production == 1 for hour in counted)
    assert replace(counted[0], forecast=Decimal(1)).errors is not None


def test_one_station_of_ten_is_a_tenth_and_a_limit_has_no_size() -> None:
    plant = PlantConfiguration(timezone="Europe/Istanbul", latitude=39, longitude=33)
    day = DAYS[0]
    start, end = local_day_bounds(day, plant.timezone)
    noon = start + timedelta(hours=12)
    station_out = IncidentEvidence(
        incident_id=1,
        revision_id=1,
        revision=1,
        recorded_at=start,
        kind="inverter",
        title="",
        notes="",
        starts_at=start,
        ends_at=end,
        effect=OutageEffect.STATIONS_OUT,
        stations_out=(3,),
        available_dc_mw=None,
        declared_configuration_id=1,
        cancelled_at=None,
    )
    truth = SpanTruth(
        location=plant,
        meters=MeterHoursBySource({}, {}),
        plans={},
        outages={"provisional": (station_out,), "settlement": ()},
        curtailed=((noon, noon + timedelta(hours=1)),),
        false_zeros={},
    )
    rows = (Row(1, day, 100, 120, 10),)
    hours = evidence._Reading(truth, "provisional", {}, {}, {}, rows, None)._hours(day, None)
    by_start = {hour.start: hour for hour in hours}
    assert by_start[noon].power_out == PowerOut()
    assert by_start[start + timedelta(hours=9)].power_out == PowerOut(Decimal(12), Decimal("0.1"))
    assert all(hour.stopped for hour in by_start.values())


def test_the_plants_day_has_a_noon() -> None:
    assert output(12) == max(map(output, range(24)))


def test_old_draft_keeps_its_original_forecast_label(series_reads: SeriesReads) -> None:
    statement = freeze(recalculated_plant(series_reads)).statement
    for block in statement["blocks"]:
        block.pop("forecast_label", None)
    context = {"comparison": statement}
    assert f"Pyracast: {statement['blocks'][0]['ours']}" in render_to_string(
        "mail/comparison.txt", context
    )
    assert ">Pyracast</td>" in render_to_string("mail/comparison.html", context)
