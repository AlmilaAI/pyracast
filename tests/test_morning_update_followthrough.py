import re
from datetime import UTC, date, datetime, timedelta
from html import escape

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.models import UserLanguagePreference
from pyracast.errors import DomainError, ErrorCode
from pyracast.forecast_method.contract import Member
from pyracast.forecasts.models import CollectionJob, DispatcherPhase
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.metering.jobs import _current
from pyracast.metering.models import EpiasCollectionJob
from pyracast.metering.scheduler import enqueue_connection
from pyracast.method_forecasts import runtime
from pyracast.method_forecasts.fetching import RunCheck, RunOutcome
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.models import MethodCheck, MethodSlotJob, SlotStatus
from pyracast.method_forecasts.operator import store_facts
from pyracast.method_forecasts.retrospective import Slot, computable_period, requested_slots
from pyracast.method_forecasts.scheduler import regions_missing_tomorrow
from pyracast.orchestration.delivery_health import Window, check, delivery_health, listed
from pyracast.orchestration.dispatcher import record_dispatch_phase
from pyracast.plants.models import MethodIssueOrigin, Plant, PlantMethodFacts
from pyracast.regions.models import Region
from pyracast.update_clock import in_update_window
from tests.support.api import verified_admin
from tests.support.delivery_health import answering_broker, recent_forecast, weather_issue
from tests.support.domain import System
from tests.support.meter_acquisition import claim_market_job as claim_epias_job
from tests.support.metering import NEXT_NIGHT, connect, connected
from tests.support.method_issues import capacity_of, enroll, neutral_plant, pending_slot
from tests.support.retrospective import held_issue, held_run
from tests.support.trash_operations import sibling, sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)

REFERENCE = datetime(2026, 12, 3, 5, 40, tzinfo=UTC)
DAY = date(2026, 12, 3)
TOMORROW = date(2026, 12, 4)
DUE = REFERENCE + timedelta(minutes=20)
NEXT_MORNING = REFERENCE + timedelta(days=1)


def test_past_days_offer_the_morning_time(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch, at=REFERENCE - timedelta(days=4))
    plant.refresh_from_db()

    period = computable_period(plant, REFERENCE)

    assert (None if period is None else period.times) == ("08:40",)


@pytest.fixture
def historical_plant(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[System, Plant, PlantMethodFacts]:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=REFERENCE)
    plant.refresh_from_db()
    return system, plant, facts


def test_a_past_day_uses_the_previous_morning_utc_reference(
    historical_plant: tuple[System, Plant, PlantMethodFacts],
) -> None:
    _, plant, _ = historical_plant
    assert requested_slots(plant, DAY, DAY, ("08:40",), NEXT_MORNING) == (
        Slot(DAY, datetime(2026, 12, 2, 5, 40, tzinfo=UTC)),
    )


def test_a_past_day_rejects_an_old_schedule_time(
    historical_plant: tuple[System, Plant, PlantMethodFacts],
) -> None:
    from pyracast.errors import DomainError, ErrorCode

    _, plant, _ = historical_plant
    with pytest.raises(DomainError) as error:
        requested_slots(plant, DAY, DAY, ("09:50",), NEXT_MORNING)
    assert (error.value.code, error.value.field) == (ErrorCode.INVALID_REQUEST, "times")


def test_an_open_past_day_request_keeps_its_stored_reference(
    historical_plant: tuple[System, Plant, PlantMethodFacts], monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.method_forecasts.models import RetrospectiveRequest, RetrospectiveUnit
    from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit

    system, plant, facts = historical_plant
    at = NEXT_MORNING.replace(hour=10)
    slot = datetime(2026, 12, 2, 6, 50, tzinfo=UTC)
    request = RetrospectiveRequest.objects.create(
        plant=plant,
        capacity=capacity_of(plant),
        facts=facts,
        actor=system.admin,
        first_day=DAY,
        last_day=DAY,
        times=["09:50"],
        created_at=at,
    )
    unit = RetrospectiveUnit.objects.create(
        request=request,
        target_date=DAY,
        slot_at=slot,
        available_at=at,
    )
    held_issue(facts, day=DAY, slot=slot, issued_at=at)
    CollectionJob.objects.filter(binding=system.binding).update(status="succeeded")
    monkeypatch.setattr(timezone, "now", lambda: at)

    deliver_retrospective_unit(unit.pk)

    unit.refresh_from_db()
    request.refresh_from_db()
    assert (request.status, request.times, unit.outcome, unit.slot_at) == (
        "finished",
        ["09:50"],
        "already_there",
        slot,
    )


@pytest.mark.parametrize(
    ("offset", "protected"),
    [(-601, False), (-600, True), (1800, True), (1801, False), (2700, False)],
)
def test_the_morning_quiet_window_applies_even_without_plants(offset: int, protected: bool) -> None:
    assert in_update_window(REFERENCE + timedelta(seconds=offset)) is protected


def test_an_afternoon_time_does_not_open_a_quiet_window() -> None:
    assert not in_update_window(REFERENCE.replace(hour=8, minute=35))


@pytest.mark.parametrize("initial", [False, True])
def test_the_nightly_meter_is_scheduled_inside_its_window(
    monkeypatch: pytest.MonkeyPatch,
    initial: bool,
) -> None:
    _, _, meter = connected(monkeypatch)
    if initial:
        type(meter).objects.filter(pk=meter.pk).update(updated_at=NEXT_NIGHT)
        meter.updated_at = NEXT_NIGHT
    if initial:
        enqueue_connection(meter, NEXT_NIGHT, initial=True)
    ids = enqueue_connection(meter, NEXT_NIGHT)
    assert ids
    job = EpiasCollectionJob.objects.get(
        pk__in=ids, target_date=NEXT_NIGHT.date() - timedelta(days=1)
    )
    assert job.retry_until == NEXT_NIGHT + timedelta(hours=6)


def test_the_nightly_meter_can_be_claimed_inside_its_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, meter = connected(monkeypatch)
    ids = enqueue_connection(meter, NEXT_NIGHT)
    job = EpiasCollectionJob.objects.get(
        pk__in=ids, target_date=NEXT_NIGHT.date() - timedelta(days=1)
    )
    assert claim_epias_job(job.pk, NEXT_NIGHT) is not None


@pytest.mark.parametrize(
    ("zone", "revision"),
    [
        ("Europe/Istanbul", False),
        ("Europe/Berlin", False),
        ("Asia/Dubai", False),
        ("Asia/Kolkata", False),
        ("UTC", False),
        ("Europe/Berlin", True),
    ],
)
def test_enrolment_requires_a_qualified_zone_for_each_revision(
    monkeypatch: pytest.MonkeyPatch, zone: str, revision: bool
) -> None:
    system, plant = neutral_plant(monkeypatch)
    if revision:
        enroll(system, plant, monkeypatch)
    Region.objects.filter(pk=system.region.pk).update(timezone=zone)
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE)
    evidence = {"expected_revision": int(revision), "region_revision": system.region.revision}
    if zone == "Europe/Istanbul":
        store_facts(
            system.admin,
            plant,
            1000,
            date(2025, 11, 1),
            "Record the calculation history",
            **evidence,
        )
        assert PlantMethodFacts.objects.filter(plant=plant, revision=1).exists()
    else:
        with pytest.raises(DomainError) as error:
            store_facts(
                system.admin,
                plant,
                1000,
                date(2025, 11, 1),
                "Record the calculation history",
                **evidence,
            )
        assert error.value.code == ErrorCode.INVALID_REQUEST
        assert (
            str(error.value.message)
            == "Forecasts are not yet available for plants at this location."
        )
        assert PlantMethodFacts.objects.filter(plant=plant).count() == int(revision)


def issue_yesterday(facts: PlantMethodFacts) -> None:
    yesterday = REFERENCE - timedelta(days=1)
    held_issue(facts, day=DAY, slot=yesterday, issued_at=yesterday, origin=MethodIssueOrigin.LIVE)


def healthy_at(system: System, at: datetime) -> None:
    recent_forecast(system, at)
    for phase in DispatcherPhase.values:
        record_dispatch_phase(phase, at)


@pytest.mark.parametrize(
    ("case", "missing"),
    [
        ("before", False),
        ("missing", True),
        ("failure", True),
        ("catch-up", False),
        ("without-facts", False),
        ("suspended", False),
        ("late-enrolment", False),
        ("unsupported-zone", False),
    ],
)
def test_the_morning_alarm_reads_eligible_live_issues_after_the_deadline(
    monkeypatch: pytest.MonkeyPatch, case: str, missing: bool
) -> None:
    system, plant = neutral_plant(monkeypatch)
    at = DUE
    if case != "without-facts":
        facts = enroll(
            system,
            plant,
            monkeypatch,
            at=DUE if case == "late-enrolment" else REFERENCE - timedelta(days=4),
        )
        if case != "late-enrolment":
            issue_yesterday(facts)
        if case in ("missing", "failure", "catch-up"):
            job = pending_slot(plant, REFERENCE)
            if case == "failure":
                type(job).objects.filter(pk=job.pk).update(status="succeeded", finished_at=DUE)
                weather_issue(plant, facts, REFERENCE, refused=False)
            if case == "catch-up":
                catch_up = REFERENCE.replace(hour=6, minute=25)
                held_issue(
                    facts,
                    day=TOMORROW,
                    slot=catch_up,
                    issued_at=catch_up,
                    reference_at=REFERENCE,
                    origin=MethodIssueOrigin.LIVE,
                )
                type(job).objects.filter(pk=job.pk).update(status="succeeded", finished_at=catch_up)
                at = catch_up + timedelta(seconds=30)
    if case == "before":
        at -= timedelta(seconds=1)
    if case == "suspended":
        Region.objects.filter(pk=system.region.pk).update(status="suspended")
    if case == "unsupported-zone":
        Region.objects.filter(pk=system.region.pk).update(timezone="Europe/Berlin")
    healthy_at(system, at)

    report = delivery_health(at)

    assert report.counts["tomorrow_missing"] == int(missing)
    assert ("tomorrow_missing" in report.alarms) is missing
    assert report.healthy is not missing


@pytest.mark.parametrize(("reference_offset", "missing"), [(70, False), (-1440, True)])
def test_a_live_next_day_forecast_counts_from_the_expected_morning_onward(
    monkeypatch: pytest.MonkeyPatch, reference_offset: int, missing: bool
) -> None:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=REFERENCE - timedelta(days=4))
    reference = REFERENCE + timedelta(minutes=reference_offset)
    held_issue(
        facts, day=TOMORROW, slot=reference, issued_at=reference, origin=MethodIssueOrigin.LIVE
    )

    assert list(regions_missing_tomorrow(REFERENCE.replace(hour=10, minute=0))) == (
        [plant.region_id] if missing else []
    )


def test_the_morning_alarm_excludes_plants_approved_after_the_reference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=REFERENCE - timedelta(days=4))
    issue_yesterday(facts)
    assert list(regions_missing_tomorrow(DUE)) == [plant.region_id]
    CollectionJob.objects.filter(binding=system.binding).update(
        scheduled_for=REFERENCE + timedelta(seconds=1)
    )
    assert list(regions_missing_tomorrow(DUE)) == [plant.region_id]

    Region.objects.filter(pk=system.region.pk).update(approved_at=REFERENCE + timedelta(seconds=1))
    assert list(regions_missing_tomorrow(DUE)) == []


def late_check(
    plant: Plant,
    reference: datetime,
    delay: int,
    outcome: str = "late",
    *,
    fallbacks: dict[str, str] | None = None,
) -> None:
    at = reference + timedelta(minutes=delay)
    job, _ = MethodSlotJob.objects.update_or_create(
        plant=plant,
        slot_at=reference,
        defaults={"available_at": reference, "status": SlotStatus.SUCCEEDED, "finished_at": at},
    )
    MethodCheck.objects.create(
        job=job,
        check_at=at,
        started_at=at,
        finished_at=at,
        issued=[{"fallbacks": fallbacks or {"icon_global": "empty"}}] if outcome == "late" else [],
        late_days=[reference.date().isoformat()] if outcome == "late" else [],
        runs=[{"outcome": outcome}],
        meter_day_complete=False,
    )


@pytest.mark.parametrize(
    ("outcomes", "zone", "listed"),
    [
        (["late", "late", "late"], "Europe/Istanbul", True),
        (["late", "late"], "Europe/Istanbul", False),
        (["key_refused", "transient", "permanent_gap"], "Europe/Istanbul", False),
        (["late", "late", "late"], "Europe/Berlin", False),
    ],
)
def test_late_weather_counts_distinct_recent_mornings_without_an_alarm(
    monkeypatch: pytest.MonkeyPatch, outcomes: list[str], zone: str, listed: bool
) -> None:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=REFERENCE - timedelta(days=15))
    issue_yesterday(facts)
    Region.objects.filter(pk=system.region.pk).update(timezone=zone)
    at = REFERENCE + timedelta(minutes=19)
    healthy_at(system, at)
    late_check(plant, REFERENCE - timedelta(days=14), 15)
    for days, outcome in enumerate(outcomes):
        late_check(plant, REFERENCE - timedelta(days=days), 15, outcome)
    late_check(plant, REFERENCE, 16, outcomes[0])

    report = delivery_health(at)

    assert report.counts["morning_weather_late"] == int(listed)
    assert "morning_weather_late" not in report.alarms
    assert report.healthy


@pytest.mark.parametrize(
    ("language", "heading", "help_text", "reason"),
    [
        (
            "en",
            "Missing forecasts",
            "The morning update has not saved the next day's forecast 20 minutes after its time.",
            "No new forecast for 4 Dec. Morning update: 3 Dec 2026, 08:40 +03",
        ),
        (
            "tr",
            "Eksik tahminler",
            "Sabah güncellemesi, saatinden 20 dakika sonra ertesi günün tahminini hâlâ kaydetmedi.",
            "4 Ara için yeni tahmin yok. Sabah güncellemesi: 3 Ara 2026, 08:40 +03",
        ),
    ],
)
def test_the_missing_forecast_reason_keeps_its_day_after_plant_midnight(
    monkeypatch: pytest.MonkeyPatch, language: str, heading: str, help_text: str, reason: str
) -> None:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=REFERENCE - timedelta(days=4))
    yesterday = REFERENCE - timedelta(days=1)
    held_issue(
        facts, day=TOMORROW, slot=yesterday, issued_at=yesterday, origin=MethodIssueOrigin.LIVE
    )
    at = REFERENCE.replace(hour=21, minute=10)
    healthy_at(system, at)
    monkeypatch.setattr(timezone, "now", lambda: at)
    client, admin = verified_admin()
    UserLanguagePreference.objects.create(user=admin, language=language)

    answering_broker(monkeypatch)
    overview = client.get("/admin/")
    response = client.get("/admin/plants/", {"issue": "tomorrow_missing", "q": plant.name})
    assert heading in overview.content.decode()
    assert b'href="?issue=tomorrow_missing"' in response.content
    html = response.content.decode()
    if language == "en":
        assert (
            html.index(">Plant</th>") < html.index(">Why listed</th>") < html.index(">Review</th>")
        )
    assert (reason in html, escape(help_text) in overview.content.decode()) == (True, True)


def test_repeated_late_weather_is_listed_for_review_in_turkish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=REFERENCE - timedelta(days=4))
    issue_yesterday(facts)
    at = REFERENCE + timedelta(minutes=19)
    healthy_at(system, at)
    monkeypatch.setattr(timezone, "now", lambda: at)
    for days in range(3):
        late_check(plant, REFERENCE - timedelta(days=days), 15)
    client, admin = verified_admin()
    answering_broker(monkeypatch)
    overview = client.get("/admin/").content.decode()
    assert "Recent outcomes need review" in overview
    assert "Morning weather data late" in overview
    assert "Scheduled in the last 24 hours" not in overview
    assert "For review" not in overview

    UserLanguagePreference.objects.create(user=admin, language="tr")
    page = client.get("/admin/plants/", {"issue": "morning_weather_late"})
    assert "Son 14 günde 3 sabah hava verisi geç geldi: icon_global" in page.content.decode()


def test_late_weather_review_names_only_late_models(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=REFERENCE - timedelta(days=4))
    issue_yesterday(facts)
    at = REFERENCE + timedelta(minutes=19)
    healthy_at(system, at)
    monkeypatch.setattr(timezone, "now", lambda: at)
    for days in range(3):
        reference = REFERENCE - timedelta(days=days)
        fallbacks = {"icon_global": "empty", "ecmwf_ifs025": "transient"}
        if days == 2:
            fallbacks["gfs_global"] = "refused_400"
        late_check(plant, reference, 15, fallbacks=fallbacks)
    client, _ = verified_admin()
    answering_broker(monkeypatch)

    page = client.get("/admin/plants/", {"issue": "morning_weather_late"})

    assert (
        "Weather data late on 3 mornings in the last 14 days: icon_global, gfs_global"
        in page.content.decode()
    )
    assert "ecmwf_ifs025" not in page.content.decode()


def run_check(
    job: MethodSlotJob,
    delay: int,
    outcomes: dict[Member, RunOutcome],
    *,
    run_offset: timedelta = timedelta(),
) -> None:
    at = job.slot_at + timedelta(minutes=delay)
    MethodCheck.objects.create(
        job=job,
        check_at=at,
        started_at=at,
        finished_at=at,
        runs=[
            RunCheck(
                member,
                gate_run(member, job.slot_at) + run_offset,
                job.slot_at.date(),
                outcome,
                None,
                True,
            ).record()
            for member, outcome in outcomes.items()
        ],
        issued=[],
        late_days=[],
        meter_day_complete=False,
    )


@pytest.mark.parametrize(
    ("recovery", "listed"),
    [
        ("transient", True),
        ("refused_400", True),
        ("complete", False),
        ("partial", False),
        ("empty", False),
    ],
)
def test_unreadable_weather_clears_only_after_readable_gate(
    monkeypatch: pytest.MonkeyPatch, recovery: str, listed: bool
) -> None:
    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch, at=REFERENCE - timedelta(days=4))
    job = MethodSlotJob.objects.create(plant=plant, slot_at=REFERENCE, available_at=REFERENCE)
    for minutes, outcome in ((0, "invalid"), (15, "transient"), (45, recovery)):
        run_check(job, minutes, {Member.ICON_GLOBAL: RunOutcome(outcome)})
    at = REFERENCE + timedelta(minutes=46)
    report = delivery_health(at)
    assert report.counts["weather_unreadable"] == int(listed)
    assert "weather_unreadable" not in report.alarms


def test_unreadable_weather_changes_mornings_at_the_last_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch, at=REFERENCE - timedelta(days=4))
    yesterday = pending_slot(plant, REFERENCE - timedelta(days=1))
    run_check(yesterday, 15, {Member.ICON_GLOBAL: RunOutcome.INVALID})
    today = pending_slot(plant, REFERENCE)
    run_check(today, 15, {Member.ICON_GLOBAL: RunOutcome.INVALID}, run_offset=-timedelta(hours=6))

    end = REFERENCE + timedelta(minutes=15)
    assert delivery_health(end - timedelta(seconds=1)).counts["weather_unreadable"] == 1
    assert delivery_health(end).counts["weather_unreadable"] == 0


def test_unreadable_review_lists_each_model_and_keeps_a_bounded_query_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch, at=REFERENCE - timedelta(days=4))
    at = REFERENCE + timedelta(minutes=16)
    healthy_at(system, at)
    monkeypatch.setattr(timezone, "now", lambda: at)
    client, _ = verified_admin()
    answering_broker(monkeypatch)
    outcomes = {Member.GFS: RunOutcome.INVALID, Member.ICON_GLOBAL: RunOutcome.INVALID}
    url = "/admin/plants/"
    params = {"issue": "weather_unreadable"}

    def finished_check(affected: Plant) -> None:
        job = MethodSlotJob.objects.create(
            plant=affected,
            slot_at=REFERENCE,
            available_at=REFERENCE,
            status=SlotStatus.SUCCEEDED,
            finished_at=at,
        )
        run_check(job, 15, outcomes)

    with CaptureQueriesContext(connection) as zero:
        baseline = delivery_health(at)
    assert baseline.counts["weather_unreadable"] == 0
    assert "No plants currently match this check." in client.get(url, params).content.decode()
    finished_check(plant)
    with CaptureQueriesContext(connection) as single:
        report = delivery_health(at)
    with CaptureQueriesContext(connection) as single_list:
        page = client.get(url, params)
    assert report.healthy == baseline.healthy
    assert report.alarms == baseline.alarms
    assert report.counts["weather_unreadable"] == 1
    text = page.content.decode()
    icon = "icon_global: unreadable at the morning update of 3 Dec 2026"
    gfs = "gfs_global: unreadable at the morning update of 3 Dec 2026"
    assert text.index(icon) < text.index(gfs)
    assert "Why listed" in text
    overview = client.get("/admin/").content.decode()
    assert "Weather data unreadable" in overview
    assert "The weather service sent data that could not be read." in overview
    assert "Review affected plants" in overview
    assert "Scheduled in the last 24 hours" not in overview

    for _ in range(2):
        other = sibling_plant(system)
        enroll(system, other, monkeypatch, at=REFERENCE - timedelta(days=4))
        finished_check(other)
    with CaptureQueriesContext(connection) as scaled:
        report = delivery_health(at)
    with CaptureQueriesContext(connection) as scaled_list:
        page = client.get(url, params)
    assert report.counts["weather_unreadable"] == 3
    assert len(page.context["plants"]) == 3
    assert len(zero) == len(single) == len(scaled) <= 12
    assert len(single_list) == len(scaled_list)


@pytest.mark.parametrize(
    ("language", "missing", "late", "tag"),
    [
        ("en", "Missing forecasts", "Morning weather data late", "For review"),
        ("tr", "Eksik tahminler", "Sabah hava verisi geç geliyor", "İnceleme için"),
    ],
)
def test_an_attention_card_tags_only_its_review_heading(
    monkeypatch: pytest.MonkeyPatch, language: str, missing: str, late: str, tag: str
) -> None:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=REFERENCE - timedelta(days=4))
    issue_yesterday(facts)
    healthy_at(system, DUE)
    monkeypatch.setattr(timezone, "now", lambda: DUE)
    for days in range(3):
        late_check(plant, REFERENCE - timedelta(days=days), 15)
    client, admin = verified_admin()
    UserLanguagePreference.objects.create(user=admin, language=language)
    answering_broker(monkeypatch)

    overview = client.get("/admin/").content.decode()

    action, review = re.findall(r'<div class="health-check-heading">(.*?)</div>', overview, re.S)
    assert missing in action
    assert late in review
    assert tag not in action
    assert tag in review
    assert overview.count(tag) == 1


def test_morning_and_meter_paths_do_not_read_the_customer_schedule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts.scheduler import _schedule
    from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
    from pyracast.notifications.reminder_slot import update_slot

    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=REFERENCE - timedelta(days=4))
    plant.refresh_from_db()
    meter = connect(plant, system.admin)
    at = REFERENCE.replace(hour=6)
    job_ids = enqueue_connection(meter, NEXT_NIGHT)
    job = EpiasCollectionJob.objects.get(
        pk__in=job_ids, target_date=NEXT_NIGHT.date() - timedelta(days=1)
    )
    reminder = ReminderSchedule(region=plant.region)
    delivery = NotificationDelivery(
        schedule=reminder, region_revision=system.binding.region_revision, scheduled_for=at
    )
    with CaptureQueriesContext(connection) as statements:
        _schedule(facts, REFERENCE - timedelta(seconds=1))
        _schedule(facts, REFERENCE)
        method_job = MethodSlotJob.objects.get(plant=plant, slot_at=REFERENCE)
        monkeypatch.setattr(timezone, "now", lambda: REFERENCE)
        assert (
            runtime._claim(
                runtime.Scope(method_job.pk, plant.pk, system.region.pk, system.tenant.pk)
            )
            is not None
        )
        assert update_slot(delivery, delivery.scheduled_for) == REFERENCE
        computable_period(plant, at)
        in_update_window(at)
        enqueue_connection(meter, NEXT_NIGHT)
        _current(job)

    assert not [
        query["sql"] for query in statements if "forecasts_collectionschedule" in query["sql"]
    ]


def test_the_past_day_console_starts_a_calculation_without_a_time_input(
    monkeypatch: pytest.MonkeyPatch,
    historical_plant: tuple[System, Plant, PlantMethodFacts],
) -> None:
    from pyracast.method_forecasts.models import RetrospectiveRequest

    system, _, facts = historical_plant
    monkeypatch.setattr(timezone, "now", lambda: NEXT_MORNING)
    client, _ = verified_admin()
    url = reverse("admin:workspace_retrospective", args=(system.region.pk,))
    page = client.get(url)
    content = page.content
    response = client.post(
        url,
        {
            "first_day": DAY,
            "last_day": DAY,
            "expected_facts": facts.pk,
            "expected_capacity": page.context["form"]["expected_capacity"].value(),
        },
    )
    assert (b'name="times"' in content, response.status_code) == (False, 302)
    assert b"Previous day, 08:40 plant time" in content
    assert RetrospectiveRequest.objects.get().times == ["08:40"]


@pytest.mark.parametrize(
    "kind", ["same-cell", "changed", "height", "expired", "other-cycle", "evening-move", "aifs"]
)
def test_grid_cell_changes_use_each_plant_point_and_expire(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    system, plant = neutral_plant(monkeypatch)
    sibling_plant(system)
    run_at = REFERENCE.replace(hour=0, minute=0)
    if kind == "expired":
        run_at -= timedelta(days=15)
    previous = run_at - timedelta(days=1)
    held_run(previous, fetched_at=previous + timedelta(hours=1))
    evening = run_at - timedelta(hours=6)
    if kind in ("other-cycle", "evening-move"):
        held_run(evening, fetched_at=evening + timedelta(hours=1), cell_latitude=39.05)
    if kind == "evening-move":
        older = evening - timedelta(days=1)
        held_run(older, fetched_at=older + timedelta(hours=1))
    if kind == "aifs":
        for cycle, latitude in ((0, 39), (18, 39.05)):
            for day in (1, 2):
                start = datetime(2026, 12, day, cycle, tzinfo=UTC)
                held_run(
                    start,
                    fetched_at=start + timedelta(hours=1),
                    member=Member.AIFS025,
                    cell_latitude=latitude,
                )
    held_run(
        run_at,
        fetched_at=run_at + timedelta(hours=1),
        cell_latitude=39.05 if kind in ("changed", "expired") else 39,
        elevation_m=1050 if kind == "height" else 1000,
    )
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE)
    client, _ = verified_admin()
    url = "/admin/plants/"
    issue = {"issue": "weather_grid_cell_changed"}
    assert client.get(url, issue).status_code == 200

    with CaptureQueriesContext(connection) as initial:
        report = delivery_health(REFERENCE)
        page = client.get(url, issue)
    for days in range(2, 6):
        earlier = run_at - timedelta(days=days)
        held_run(earlier, fetched_at=earlier + timedelta(hours=1))
    with CaptureQueriesContext(connection) as scaled:
        assert delivery_health(REFERENCE).counts == report.counts
        response = client.get(url, issue)

    changed = kind in ("changed", "height", "evening-move")
    assert report.counts["weather_grid_cell_changed"] == int(changed)
    assert "weather_grid_cell_changed" not in report.alarms
    assert len(scaled) == len(initial)
    assert [row.id for row in response.context["plants"]] == ([plant.region_id] if changed else [])
    assert page.context["plants"] == response.context["plants"]
    if changed:
        change = "height" if kind == "height" else "grid cell"
        occurred = "2 Dec 2026, 18:00 UTC" if kind == "evening-move" else "3 Dec 2026, 00:00 UTC"
        assert f"icon_global: {change} changed on the run of {occurred}" in (
            response.content.decode()
        )
        if kind == "evening-move":
            assert (
                "icon_global: grid cell changed on the run of 3 Dec"
                not in response.content.decode()
            )


@pytest.fixture
def grid_reversal(monkeypatch: pytest.MonkeyPatch) -> System:
    system, _ = neutral_plant(monkeypatch)
    first = datetime(2026, 11, 30, tzinfo=UTC)
    for day, latitude in enumerate((39, 39.05, 39)):
        run = first + timedelta(days=day)
        held_run(run, fetched_at=run + timedelta(hours=1), cell_latitude=latitude)
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE)
    return system


@pytest.mark.parametrize(
    ("language", "reasons"),
    [
        (
            "en",
            (
                "icon_global: grid cell changed on the run of 2 Dec 2026, 00:00 UTC",
                "icon_global: grid cell changed on the run of 1 Dec 2026, 00:00 UTC",
            ),
        ),
        (
            "tr",
            (
                "icon_global: 2 Ara 2026, 00:00 UTC yay\u0131n\u0131nda "
                "\u0131zgara hücresi değişti",
                "icon_global: 1 Ara 2026, 00:00 UTC yay\u0131n\u0131nda "
                "\u0131zgara hücresi değişti",
            ),
        ),
    ],
)
def test_a_grid_cell_reversal_lists_each_change_as_a_past_event(
    grid_reversal: System, language: str, reasons: tuple[str, str]
) -> None:
    client, admin = verified_admin()
    UserLanguagePreference.objects.create(user=admin, language=language)

    page = client.get("/admin/plants/", {"issue": "weather_grid_cell_changed"})

    assert [(row.id, row.issue_reasons) for row in page.context["plants"]] == [
        (grid_reversal.region.pk, reasons)
    ]
    assert all(reason in page.content.decode() for reason in reasons)


def test_grid_reasons_share_one_cell_with_a_span_for_each_event(grid_reversal: System) -> None:
    client, _ = verified_admin()

    page = client.get("/admin/plants/", {"issue": "weather_grid_cell_changed"})

    cell = re.search(r'<td data-label="Why listed">(.*?)</td>', page.content.decode(), re.S)
    assert cell is not None
    assert "<br" not in cell[1]
    assert re.fullmatch(
        r'\s*<span class="cell">\s*<span>[^<]+</span>\s*<span>[^<]+</span>\s*</span>\s*',
        cell[1],
    )


def test_a_height_only_change_names_the_event_in_turkish(monkeypatch: pytest.MonkeyPatch) -> None:
    neutral_plant(monkeypatch)
    first = datetime(2026, 11, 30, tzinfo=UTC)
    run = first + timedelta(days=1)
    held_run(first, fetched_at=first + timedelta(hours=1))
    held_run(run, fetched_at=run + timedelta(hours=1), elevation_m=1050)
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE)
    client, admin = verified_admin()
    UserLanguagePreference.objects.create(user=admin, language="tr")

    page = client.get("/admin/plants/", {"issue": "weather_grid_cell_changed"})

    assert "icon_global: 1 Ara 2026, 00:00 UTC yay\u0131n\u0131nda rak\u0131m değişti" in (
        page.content.decode()
    )


@pytest.mark.parametrize(
    ("language", "heading", "help_text", "recent"),
    [
        (
            "en",
            "Weather grid cell or height changed",
            "The weather service changed the grid cell or height it uses for these plants' "
            "locations. Stored data stays as it is and forecasts continue.",
            "Scheduled in the last 24 hours",
        ),
        (
            "tr",
            "Hava \u0131zgara hücresi veya rak\u0131m\u0131 değişti",
            "Hava servisi bu santrallerin konumlar\u0131 için kulland\u0131ğ\u0131 "
            "\u0131zgara hücresini veya rak\u0131m\u0131 değiştirdi. "
            "Kay\u0131tl\u0131 veri olduğu gibi kal\u0131r, tahminler sürer.",
            "Son 24 saat için planlanan",
        ),
    ],
)
def test_the_grid_advisory_uses_its_own_lookback_on_overview(
    grid_reversal: System, language: str, heading: str, help_text: str, recent: str
) -> None:
    healthy_at(grid_reversal, REFERENCE)
    client, admin = verified_admin()
    UserLanguagePreference.objects.create(user=admin, language=language)

    page = client.get("/admin/")

    assert [item.key for item in page.context["health_summary"].checks] == [
        "plants_not_forecast_yet",
        "weather_grid_cell_changed",
    ]
    overview = page.content.decode()
    assert recent not in overview
    assert heading in overview
    assert escape(help_text) in overview


def test_grid_health_checks_only_active_approved_regions_with_plants(
    grid_reversal: System,
) -> None:
    trashed = sibling_plant(grid_reversal)
    suspended = sibling_plant(grid_reversal)
    empty, _ = sibling(grid_reversal)
    Region.objects.filter(pk=trashed.region_id).update(
        latitude=39, longitude=35, deleted_at=REFERENCE
    )
    Region.objects.filter(pk=suspended.region_id).update(
        latitude=39.001, longitude=35, status="suspended"
    )
    Region.objects.filter(pk=empty.pk).update(latitude=39.002, longitude=35)
    grid_check = check("weather_grid_cell_changed")
    window = Window(REFERENCE, timedelta(minutes=5))

    with CaptureQueriesContext(connection) as queries:
        ids = list(listed(grid_check, window).values_list("pk", flat=True))

    assert ids == [grid_reversal.region.pk]
    assert delivery_health(REFERENCE).counts[grid_check.key] == 1
    assert queries[0]["sql"].count('FROM "regions_region"') == 1


def test_grid_checks_match_weather_stored_at_the_rounded_plant_point(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = neutral_plant(monkeypatch)
    latitude, longitude = 38.765, 35.4849
    Region.objects.filter(pk=system.region.pk).update(latitude=latitude, longitude=longitude)
    point = (coordinate_decimal(latitude), coordinate_decimal(longitude))
    previous = datetime(2026, 11, 30, tzinfo=UTC)
    run = previous + timedelta(days=1)
    held_run(previous, fetched_at=previous + timedelta(hours=1), point=point)
    held_run(run, fetched_at=run + timedelta(hours=1), point=point, cell_latitude=39.05)
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE)
    client, _ = verified_admin()

    assert delivery_health(REFERENCE).counts["weather_grid_cell_changed"] == 1
    page = client.get("/admin/plants/", {"issue": "weather_grid_cell_changed"})
    assert [row.id for row in page.context["plants"]] == [plant.region_id]


@pytest.mark.parametrize("latest_changed", [True, False])
def test_only_the_latest_version_of_a_weather_run_decides_a_grid_change(
    monkeypatch: pytest.MonkeyPatch, latest_changed: bool
) -> None:
    _, plant = neutral_plant(monkeypatch)
    previous = datetime(2026, 11, 30, tzinfo=UTC)
    run = previous + timedelta(days=1)
    held_run(previous, fetched_at=previous + timedelta(hours=1))
    held_run(
        run, fetched_at=run + timedelta(hours=1), cell_latitude=39 if latest_changed else 39.05
    )
    held_run(
        run,
        fetched_at=run + timedelta(hours=2),
        cell_latitude=39.05 if latest_changed else 39,
        version=2,
    )
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE)
    client, _ = verified_admin()

    assert delivery_health(REFERENCE).counts["weather_grid_cell_changed"] == int(latest_changed)
    page = client.get("/admin/plants/", {"issue": "weather_grid_cell_changed"})
    assert [(row.id, len(row.issue_reasons)) for row in page.context["plants"]] == (
        [(plant.region_id, 1)] if latest_changed else []
    )


@pytest.mark.parametrize(
    ("language", "label"),
    [("en", "Latest forecast"), ("tr", "Son tahmin")],
)
def test_console_plant_pages_label_the_latest_forecast(
    monkeypatch: pytest.MonkeyPatch, language: str, label: str
) -> None:
    system, _ = neutral_plant(monkeypatch)
    client, admin = verified_admin()
    UserLanguagePreference.objects.create(user=admin, language=language)

    plants = client.get("/admin/plants/").content.decode()
    review = client.get(reverse("admin:workspace_plant", args=(system.region.pk,))).content.decode()

    assert f'<th scope="col">{label}</th>' in plants
    assert f'<td data-label="{label}">' in plants
    assert f"<dt>{label}</dt>" in review


@pytest.mark.parametrize("series", ["open-blend-v2", "open-blend-v3", "open-blend-v4"])
def test_warmup_and_refused_plants_do_not_alarm_while_issued_plants_alarm_when_missing(
    monkeypatch: pytest.MonkeyPatch, series: str
) -> None:
    from decimal import Decimal

    from dramatiq import Message
    from dramatiq.brokers.stub import StubBroker

    from pyracast.hosted_weather.models import WeatherHistoryLoad, WeatherHistoryStatus
    from pyracast.method_forecasts.runtime import deliver_method_issue
    from pyracast.orchestration.dispatcher import phases
    from pyracast.orchestration.kinds import METHOD_ISSUE, register_actors
    from pyracast.plants.capacity import (
        CapacityArray,
        Row,
        StorageSpec,
        record_capacity,
    )
    from pyracast.plants.models import (
        ArrayPlacement,
        CapacityOrigin,
        MethodIssue,
        MethodIssueStatus,
        MountKind,
        StorageCoupling,
        ThermalClass,
    )
    from tests.support.method_issues import HISTORY_FROM, TRACKING_ARRAYS

    def create_issue(
        facts: PlantMethodFacts,
        *,
        version: str,
        day: date,
        slot: datetime,
        origin: MethodIssueOrigin = MethodIssueOrigin.LIVE,
        status: MethodIssueStatus = MethodIssueStatus.ISSUED,
        mode: str = "paid",
    ) -> MethodIssue:
        return MethodIssue.objects.create(
            plant=facts.plant,
            capacity=capacity_of(facts.plant),
            configuration=facts.plant.current_configuration,
            facts=facts,
            version=version,
            slot_at=slot,
            reference_at=slot,
            target_date=day,
            cutoff_at=slot + timedelta(days=1),
            issued_at=slot + timedelta(days=1)
            if origin == MethodIssueOrigin.RETROSPECTIVE
            else slot,
            mode=mode,
            origin=origin,
            status=status,
            inputs={},
            payloads={"30": {}, "60": {}} if status == MethodIssueStatus.ISSUED else None,
            outage_scenarios={"30": {}, "60": {}} if status == MethodIssueStatus.ISSUED else None,
            steps=[{}] if status == MethodIssueStatus.ISSUED else None,
            diagnostics={},
        )

    system, plant = neutral_plant(monkeypatch)
    if series == "open-blend-v3":
        served_arrays = (
            CapacityArray(
                dc_share=Decimal("1.000000"),
                placement=ArrayPlacement.ROOF,
                mount=MountKind.FIXED,
                tilt=15.0,
                azimuth=180.0,
                gamma_pdc=-0.0035,
                thermal_class=ThermalClass.SEMI_INTEGRATED,
            ),
        )
    else:
        served_arrays = TRACKING_ARRAYS
    facts = enroll(
        system,
        plant,
        monkeypatch,
        at=REFERENCE - timedelta(days=4),
        rows=(Row(1, HISTORY_FROM, 70.0, 92.0, arrays=served_arrays),),
    )

    monkeypatch.setattr(timezone, "now", lambda: DUE)
    healthy_at(system, DUE)
    answering_broker(monkeypatch)
    client, admin = verified_admin()
    UserLanguagePreference.objects.create(user=admin, language="en")

    # (1a) Open WeatherHistoryLoad -> warming up, no tomorrow_missing alarm.
    load = WeatherHistoryLoad.objects.create(
        plant=plant,
        region_revision=system.region.revision,
        latitude=system.region.latitude,
        longitude=system.region.longitude,
        mode="paid",
        first_day=HISTORY_FROM,
        until=DUE,
        planned=100,
        calls=10,
        status=WeatherHistoryStatus.QUEUED,
        created_at=REFERENCE - timedelta(days=2),
    )
    assert list(regions_missing_tomorrow(DUE)) == []
    report = delivery_health(DUE)
    assert report.counts["tomorrow_missing"] == 0
    assert report.counts["plants_not_forecast_yet"] == 1
    assert report.healthy is True
    html = client.get("/admin/plants/", {"issue": "plants_not_forecast_yet"}).content.decode()
    assert "Downloading weather history." in html

    # (1b) Load finished; live rows are still short_meter_history / short_analog_history.
    load.status = WeatherHistoryStatus.FINISHED
    load.save(update_fields=("status",))
    create_issue(
        facts,
        version=series,
        day=DAY,
        slot=REFERENCE - timedelta(days=2),
        status=MethodIssueStatus.SHORT_METER_HISTORY,
    )
    create_issue(
        facts,
        version=series,
        day=TOMORROW,
        slot=REFERENCE - timedelta(days=1),
        status=MethodIssueStatus.SHORT_ANALOG_HISTORY,
    )
    assert list(regions_missing_tomorrow(DUE)) == []
    report = delivery_health(DUE)
    assert report.counts["tomorrow_missing"] == 0
    assert report.counts["plants_not_forecast_yet"] == 1
    assert report.healthy is True
    html = client.get("/admin/plants/", {"issue": "plants_not_forecast_yet"}).content.decode()
    assert "No production data yet." in html

    # (1c) Retrospective ISSUED row and mode="free" live ISSUED row do NOT arm tomorrow_missing.
    create_issue(
        facts,
        version=series,
        day=DAY - timedelta(days=2),
        slot=REFERENCE - timedelta(days=3),
        origin=MethodIssueOrigin.RETROSPECTIVE,
        status=MethodIssueStatus.ISSUED,
        mode="paid",
    )
    create_issue(
        facts,
        version=series,
        day=DAY,
        slot=REFERENCE - timedelta(days=1, minutes=30),
        origin=MethodIssueOrigin.LIVE,
        status=MethodIssueStatus.ISSUED,
        mode="free",
    )
    assert list(regions_missing_tomorrow(DUE)) == []
    report = delivery_health(DUE)
    assert report.counts["tomorrow_missing"] == 0
    assert report.counts["plants_not_forecast_yet"] == 1
    assert report.healthy is True

    # First paid live ISSUED row yesterday arms tomorrow_missing and clears warm-up listing.
    create_issue(
        facts,
        version=series,
        day=DAY,
        slot=REFERENCE - timedelta(days=1),
        origin=MethodIssueOrigin.LIVE,
        status=MethodIssueStatus.ISSUED,
        mode="paid",
    )
    assert list(regions_missing_tomorrow(DUE)) == [plant.region_id]
    report = delivery_health(DUE)
    assert report.counts["plants_not_forecast_yet"] == 0
    assert report.counts["tomorrow_missing"] == 1
    assert report.healthy is False

    # Saving today's tomorrow paid live ISSUED row clears tomorrow_missing.
    today_tomorrow_issue = create_issue(
        facts,
        version=series,
        day=TOMORROW,
        slot=REFERENCE,
        origin=MethodIssueOrigin.LIVE,
        status=MethodIssueStatus.ISSUED,
        mode="paid",
    )
    assert list(regions_missing_tomorrow(DUE)) == []
    report = delivery_health(DUE)
    assert report.counts["tomorrow_missing"] == 0
    assert report.healthy is True

    # (2) Previously issued plant edited to a Ruling 3 refusal and later repaired same day.
    today_tomorrow_issue.delete()
    record_capacity(
        plant,
        (
            Row(
                1,
                HISTORY_FROM,
                70.0,
                92.0,
                arrays=served_arrays,
                storage=StorageSpec(present=True, coupling=StorageCoupling.AC),
            ),
        ),
        actor=system.admin,
        origin=CapacityOrigin.PLATFORM,
        recorded_at=REFERENCE - timedelta(hours=1),
        revision=capacity_of(plant).revision + 1,
    )
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE + timedelta(seconds=5))
    job = pending_slot(plant, REFERENCE)
    deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert job.status == SlotStatus.FAILED
    assert job.last_error == MethodIssueStatus.UNSUPPORTED_SITE_EQUIPMENT

    monkeypatch.setattr(timezone, "now", lambda: DUE)
    report = delivery_health(DUE)
    assert report.counts["failed_method_jobs"] == 0
    assert report.counts["tomorrow_missing"] == 0
    assert report.counts["plants_not_forecast_yet"] == 1
    assert report.healthy is True
    html = client.get("/admin/plants/", {"issue": "plants_not_forecast_yet"}).content.decode()
    assert "Storage is behind the measured meter." in html

    # Same-day repair: no second morning job opens today; tomorrow_missing alarms until next day.
    later = DUE + timedelta(hours=1)
    record_capacity(
        plant,
        (Row(1, HISTORY_FROM, 70.0, 92.0, arrays=served_arrays),),
        actor=system.admin,
        origin=CapacityOrigin.PLATFORM,
        recorded_at=later,
        revision=capacity_of(plant).revision + 1,
    )

    def refresh_health(at: datetime) -> None:
        for phase in DispatcherPhase.values:
            record_dispatch_phase(phase, at)

    monkeypatch.setattr(timezone, "now", lambda: later)
    refresh_health(later)
    broker = StubBroker()
    actors = register_actors(broker)
    try:
        for name, operation in phases(actors, later):
            if name == "method":
                assert not operation().error
        queue = broker.queues[actors[METHOD_ISSUE.actor].queue_name]
        assert queue.qsize() == 0
    finally:
        broker.close()

    assert MethodSlotJob.objects.filter(plant=plant, slot_at=REFERENCE).count() == 1
    report = delivery_health(later)
    assert report.counts["failed_method_jobs"] == 0
    assert report.counts["plants_not_forecast_yet"] == 0
    assert report.counts["tomorrow_missing"] == 1
    assert report.healthy is False

    # Next morning opens a new job and issuing live clears tomorrow_missing.
    next_due = NEXT_MORNING + timedelta(minutes=20)
    monkeypatch.setattr(timezone, "now", lambda: NEXT_MORNING + timedelta(seconds=5))
    broker = StubBroker()
    actors = register_actors(broker)
    try:
        for name, operation in phases(actors, NEXT_MORNING + timedelta(seconds=5)):
            if name == "method":
                assert not operation().error
        queue = broker.queues[actors[METHOD_ISSUE.actor].queue_name]
        messages = [Message.decode(queue.get_nowait()).args[0] for _ in range(queue.qsize())]
        assert len(messages) == 1
    finally:
        broker.close()

    MethodSlotJob.objects.filter(pk=messages[0]).update(
        status=SlotStatus.SUCCEEDED, finished_at=NEXT_MORNING + timedelta(minutes=1)
    )
    create_issue(
        facts,
        version=series,
        day=TOMORROW + timedelta(days=1),
        slot=NEXT_MORNING,
        origin=MethodIssueOrigin.LIVE,
        status=MethodIssueStatus.ISSUED,
        mode="paid",
    )
    monkeypatch.setattr(timezone, "now", lambda: next_due)
    refresh_health(next_due)
    report = delivery_health(next_due)
    assert report.counts["tomorrow_missing"] == 0
    assert report.counts["failed_method_jobs"] == 0
    assert report.healthy is True
