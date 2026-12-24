from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from io import BytesIO
from uuid import UUID, uuid4

import pytest
from django.contrib.auth.models import User
from django.test import override_settings
from django.utils import timezone
from openpyxl import load_workbook

from pyracast.accounts.authorization import Member, Platform
from pyracast.errors import ConflictError, DomainError
from pyracast.incidents.models import OutageEffect, PlantIncident
from pyracast.incidents.operations import finish_incident, save_incident
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.as_issued_reads import SpanTruth
from pyracast.outreach import evidence, operations, queue
from pyracast.outreach.comparisons import compare_plant, drop_unused_comparisons
from pyracast.outreach.figures import LeftOut, Origin, Reason
from pyracast.outreach.models import Comparison, OutreachKind, OutreachMail
from pyracast.outreach.people import Person, team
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
from tests.support.outreach import (
    CONNECTED,
    Mailbox,
    add_contact,
    firm_with_team,
    plan,
    platform_operator,
    seen,
    sender,
)
from tests.support.pinned_losses import pinned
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
        people,
        "Örnek GES: Ekim 2026",
        MESSAGE,
        kind=kind,
        closing="Tabloyu göndereyim mi?",
        comparison=comparison or freeze(plant),
    )


def operator_of_the_test() -> User:
    return User.objects.filter(username="deniz").first() or platform_operator()


def partial_outage(read: SeriesReads, day: date) -> PlantIncident:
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
        ends_at=start + timedelta(days=1),
        effect=OutageEffect.REDUCED_CAPACITY,
        stations_out=[],
        available_dc_mw=50,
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
    plan_error = sum((error for error, _ in errors), Decimal()) / len(errors)
    our_error = sum((error for _, error in errors), Decimal()) / len(errors)
    text = OutreachMail.objects.get().text
    assert f"İlk KGÜP: {shown(plan_error)}" in text
    assert f"Pyracast: {shown(our_error)}" in text
    assert "8 Ekim" in text
    assert text.index("Saat saat") < text.index("İlk KGÜP") < text.index("Tabloyu göndereyim")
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
    assert "İlk KGÜP" not in str(sent.body)

    twice = write(plant, team(plant.firm), Comparison.objects.get(), OutreachKind.TABLE)
    with pytest.raises(DomainError, match="got this comparison before"):
        plan(operator, twice, NOW)


def test_an_issued_month_counts_the_last_forecast_before_noon(series_reads: SeriesReads) -> None:
    plant = planned_plant(series_reads)
    missing = DAYS[9]
    for day in DAYS:
        plant.measure(day, energies())
        if day != missing:
            plant.issue(day, energies(3))
    plant.issue(DAYS[0], energies(), clock=(NOW.replace(hour=14, minute=0)).time())
    figures = compare_plant(series_reads.plant, NOW).figures
    month = figures.month
    assert (month.origin, month.reason, month.percent) == (Origin.ISSUED, None, 25)
    assert (month.days, month.counted_days) == (31, 30)
    assert month.largest_gap == (LeftOut.NO_FORECAST, 1)
    assert month.errors.ours * 4 == month.errors.plan * 3
    assert all(hour.issued_at is not None for hour in month.counted)
    table = load_workbook(BytesIO(bytes(freeze(plant).table)))["Saatler"]
    assert table["G2"].value == datetime(2026, 9, 30, 8)


def test_output_two_hours_late_is_no_comparison(series_reads: SeriesReads) -> None:
    plant = planned_plant(series_reads)
    late = {hour + 2: value for hour, value in energies().items()}
    for day in DAYS:
        plant.recalculate(day, energies(3))
        plant.measure(day, late)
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
    submission = write(plant, [contact], freeze(plant))
    with pytest.raises(ConflictError, match="other people"):
        write(plant, team(plant.firm), private(plant), submission=submission)

    Comparison.objects.update(public=False)
    (planned,) = plan(operator, submission, NOW)
    queue.send_outreach_mail(planned.pk, LEAVES)
    planned.refresh_from_db()
    assert (planned.status, planned.held_back) == ("draft", "not_of_the_firm")
    assert Mailbox.sent == []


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
    assert [message.to for message in Mailbox.sent] == [[planned.address]]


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
    counted = list(reading._hours(sunday, None, doubted=False))
    starts = [hour.start for hour in counted]
    assert starts == sorted(set(starts))
    assert 10 <= len(starts) <= 12
    assert all(hour.plan == 2 and hour.production == 1 for hour in counted)
    assert replace(counted[0], forecast=Decimal(1)).errors is not None


def test_the_plants_day_has_a_noon() -> None:
    assert output(12) == max(map(output, range(24)))
