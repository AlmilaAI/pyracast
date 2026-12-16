from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.db import connections
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Platform
from pyracast.errors import ConflictError
from pyracast.forecast_method.contract import Member
from pyracast.hosted_weather.models import HostedRun, WeatherPurchaseAttempt
from pyracast.hosted_weather.selection import admissible_runs, evaluate_held_weather
from pyracast.method_forecasts.models import RetrospectiveRequest
from pyracast.method_forecasts.operator import reconcile_method_facts, store_facts
from pyracast.method_forecasts.retrospective import latest_facts
from pyracast.method_forecasts.retrospective_reconcile import reconcile_retrospective
from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.method_forecasts.status import export_inputs
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.openmeteo.access import Mode
from pyracast.plants.models import MethodIssue, Plant, PlantMethodFacts
from pyracast.regions.operations import correct_location
from pyracast.trash import restore_region, trash_region
from tests.support.api import verified_admin
from tests.support.approvals import approve_region
from tests.support.domain import System
from tests.support.hosted_weather import seed_hosted_runs
from tests.support.method_issues import (
    HISTORY_FROM,
    capacity_of,
    count_stations,
    enrol_capacity,
    enroll,
    fake_version,
    neutral_plant,
    pending_slot,
    recorded_access,
)
from tests.support.morning import (
    CATCH_UP,
    DAY,
    HOUR,
    REFERENCE,
    TOMORROW,
    Morning,
    morning_version,
)
from tests.support.morning import morning as morning
from tests.support.retrospective import NOW, SLOT, held_issue, held_run
from tests.support.weather_acquisitions import NAMED, POINT, START, purchase, series
from tests.support.weather_loads import WeatherScenario, weather_feed
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True)
WITHDRAW = NOW + HOUR
RUN = SLOT.replace(hour=0, minute=0)


def withdraw(actor: User, run_id: int, now: datetime = WITHDRAW) -> None:
    from pyracast.orchestration.weather_withdrawal import (
        preview_run_withdrawal,
        withdraw_hosted_run,
    )

    access = Platform(actor)
    preview = preview_run_withdrawal(access, run_id, now=now)
    withdraw_hosted_run(access, run_id, reason="Bad sensor", preview_token=preview.token, now=now)


def automatic(plant: Plant, run: HostedRun, at: datetime = NOW - HOUR) -> PlantMethodFacts:
    return PlantMethodFacts.objects.create(
        plant=plant,
        revision=1,
        latitude=plant.region.latitude,
        longitude=plant.region.longitude,
        history_from=HISTORY_FROM,
        altitude_m=run.elevation_m,
        source_run=run,
        origin="system",
        recorded_at=at,
    )


@pytest.fixture
def site(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> tuple[System, Plant, HostedRun]:
    system, plant = neutral_plant(monkeypatch)
    recorded_access(monkeypatch, settings)
    monkeypatch.setattr(timezone, "now", lambda: WITHDRAW)
    enrol_capacity(plant, system.admin, NOW - 2 * HOUR)
    plant.refresh_from_db()
    return system, plant, held_run(RUN, fetched_at=NOW - 2 * HOUR)


def unchanged(estimate: MethodIssue) -> None:
    reconcile_retrospective(WITHDRAW)
    assert not RetrospectiveRequest.objects.exists()
    assert MethodIssue.objects.filter(pk=estimate.pk).values().get() == {
        k: v for k, v in vars(estimate).items() if not k.startswith("_")
    }


def test_restored_plant_rechecks_facts_whose_source_was_withdrawn_while_trashed(
    site: tuple[System, Plant, HostedRun],
) -> None:
    system, plant, run = site
    estimate = held_issue(automatic(plant, run))
    held_run(RUN, fetched_at=NOW, version=2, elevation_m=850)
    access = Platform(system.admin)
    trash_region(access, system.tenant.pk, plant.region_id)
    withdraw(system.admin, run.pk)
    restore_region(access, system.tenant.pk, plant.region_id)
    assert latest_facts(plant, WITHDRAW) is None
    (fresh,) = reconcile_method_facts(WITHDRAW)
    assert fresh.reassessed_for_withdrawal_id == run.pk
    assert fresh.effective_from == WITHDRAW
    assert plant.withdrawal_impacts.get().recorded_issue_id == estimate.pk
    unchanged(estimate)


@pytest.mark.parametrize("delayed", [False, True])
@pytest.mark.parametrize("altitude", [1000, 780])
def test_withdrawal_and_reassessed_system_facts_queue_no_automatic_replacement(
    site: tuple[System, Plant, HostedRun], delayed: bool, altitude: int
) -> None:
    system, plant, run = site
    facts = automatic(plant, run)
    estimate = held_issue(facts)
    if delayed:
        withdraw(system.admin, run.pk)
        assert latest_facts(plant, WITHDRAW) is None
    survivor = held_run(
        RUN, version=2, fetched_at=WITHDRAW if delayed else NOW, elevation_m=altitude
    )
    if not delayed:
        withdraw(system.admin, run.pk)
    reconcile_method_facts(WITHDRAW)
    current = latest_facts(plant, WITHDRAW)
    assert current
    assert current.altitude_m == altitude
    if altitude == 1000:
        assert current == facts
        assert PlantMethodFacts.objects.count() == 1
        assert current.validities.get().source_run == survivor
    else:
        assert current.effective_from == WITHDRAW
        assert current.source_run == survivor
        assert current.reassessed_for_withdrawal_id == run.pk
    assert latest_facts(plant, NOW) == facts
    unchanged(estimate)


def test_withdrawal_reassesses_system_facts_preserves_person_facts_and_holds_without_source(
    site: tuple[System, Plant, HostedRun], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, run = site
    facts = automatic(plant, run)
    peer, other = neutral_plant(monkeypatch, label="Peer")
    person = enroll(peer, other, monkeypatch)
    withdraw(system.admin, run.pk)
    assert latest_facts(other, WITHDRAW) == person
    assert latest_facts(plant, WITHDRAW) is None
    facts.refresh_from_db()
    assert facts.source_run == run
    assert not WeatherPurchaseAttempt.objects.exists()


def replaced(request: RetrospectiveRequest, old: MethodIssue) -> MethodIssue:
    unit = request.units.get()
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert (unit.outcome, unit.reason) == ("replaced", "")
    new = MethodIssue.objects.get(plant=old.plant, target_date=old.target_date)
    assert new.pk != old.pk
    return new


def test_person_site_change_refreshes_applicable_past_days_through_rc1(
    site: tuple[System, Plant, HostedRun], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, run = site
    fake_version(monkeypatch)
    estimate = held_issue(automatic(plant, run))
    held_run(RUN, fetched_at=NOW, member=Member.GFS)
    change = correct_location(
        Platform(system.admin),
        plant.region_id,
        expected_revision=plant.region.revision,
        latitude=39.004,
        longitude=35.004,
    )
    approve_region(system.admin, plant.region_id, None, WITHDRAW, verified_market_code=False)
    plant.refresh_from_db()
    (fresh,) = reconcile_method_facts(WITHDRAW)
    assert fresh.site_location_change_id == change.pk
    assert fresh.effective_from is None
    reconcile_retrospective(WITHDRAW)
    new = replaced(RetrospectiveRequest.objects.get(origin="automatic"), estimate)
    assert new.facts == fresh
    corrected = store_facts(
        system.admin,
        plant,
        832,
        fresh.history_from,
        "Survey",
        expected_revision=fresh.revision,
        region_revision=plant.region.revision,
    )
    reconcile_retrospective(WITHDRAW)
    assert replaced(RetrospectiveRequest.objects.latest("pk"), new).facts == corrected


@pytest.mark.parametrize("survey", [True, False])
def test_explicit_operator_start_after_withdrawal_replaces_listed_past_days(
    site: tuple[System, Plant, HostedRun], monkeypatch: pytest.MonkeyPatch, survey: bool
) -> None:
    from pyracast.method_forecasts.retrospective import start_withdrawal_replacement

    system, plant, run = site
    fake_version(monkeypatch)
    facts = enroll(system, plant, monkeypatch) if survey else automatic(plant, run)
    estimate = held_issue(facts)
    # Pin the exact run as target weather even for surveyed sites.
    from tests.support.invariants import stored_again

    estimate.inputs.update(weather_ids=[run.pk], target_runs={run.model: {"id": run.pk}})
    stored_again(estimate)
    held_run(RUN, fetched_at=NOW, member=Member.GFS)
    held_run(RUN, fetched_at=NOW, version=2, elevation_m=890)
    withdraw(system.admin, run.pk)
    fresh = latest_facts(plant, WITHDRAW)
    assert fresh
    assert (fresh == facts) == survey
    request = start_withdrawal_replacement(
        system.admin,
        run.pk,
        plant.region_id,
        expected_facts=fresh.pk,
        expected_capacity=capacity_of(plant).pk,
        now=WITHDRAW,
    )
    new = replaced(request, estimate)
    assert new.facts == fresh
    assert run.pk not in new.inputs["weather_ids"]
    reconcile_retrospective(WITHDRAW)
    assert RetrospectiveRequest.objects.count() == 1
    count_stations(plant, system.admin, WITHDRAW)
    reconcile_retrospective(WITHDRAW)
    assert replaced(RetrospectiveRequest.objects.get(origin="automatic"), new).facts == fresh


@pytest.mark.parametrize("state", ["sent", "frozen", "pending", "retry", "upcoming", "none"])
def test_withdrawal_preview_and_audit_record_live_issues_and_mail_state(
    morning: Morning, state: str
) -> None:
    from pyracast.orchestration.weather_withdrawal import (
        preview_run_withdrawal,
        withdraw_hosted_run,
    )

    morning_version(morning)
    morning.cycle(REFERENCE)
    issue = morning.rows().get(target_date=TOMORROW)
    run_id = next(iter(issue.inputs["target_runs"].values()))["id"]
    now = REFERENCE + timedelta(minutes=21)
    schedule = ReminderSchedule.objects.get()
    schedule.enabled = state == "upcoming"
    schedule.save()
    if state not in ("upcoming", "none"):
        frozen = state in ("sent", "frozen")
        NotificationDelivery.objects.create(
            schedule=schedule,
            scheduled_for=now,
            available_at=now,
            preparation_deadline=now + HOUR,
            region_revision=morning.plant.region.revision,
            status="pending" if state == "frozen" else state,
            method_issue=issue if frozen else None,
            prepared_at=now if frozen else None,
            forecast_kind="current" if frozen else "",
            sent_at=now if state == "sent" else None,
        )
    before = list(NotificationDelivery.objects.values())
    access = Platform(morning.system.admin)
    preview = preview_run_withdrawal(access, run_id, now=now)
    expected = state if state in ("sent", "none") else "pending"
    assert (issue.pk, expected) in [
        (row.recorded_issue_id, row.mail_status) for row in preview.impacts
    ]
    with pytest.raises(ConflictError):
        withdraw_hosted_run(
            access, run_id, preview_token=preview.token + "x", reason="Fault", now=now
        )
    withdraw_hosted_run(access, run_id, preview_token=preview.token, reason="Fault", now=now)
    assert morning.plant.withdrawal_impacts.get(recorded_issue_id=issue.pk).mail_status == expected
    assert list(NotificationDelivery.objects.values()) == before
    assert morning.rows().get(pk=issue.pk).inputs == issue.inputs


def test_tomorrow_issue_after_same_morning_withdrawal_excludes_withdrawn_run(
    morning: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    morning_version(morning)
    morning.cycle(REFERENCE)
    prior = morning.rows().get(target_date=TOMORROW)
    run_id = next(iter(prior.inputs["target_runs"].values()))["id"]
    system, plant = neutral_plant(monkeypatch, label="Sibling")
    enrol_capacity(plant, system.admin, REFERENCE - DAY)
    facts = automatic(plant, HostedRun.objects.get(pk=run_id), REFERENCE)
    job = pending_slot(plant, REFERENCE)
    morning.now = REFERENCE + timedelta(minutes=20)
    withdraw(morning.system.admin, run_id, morning.now)
    morning.now = CATCH_UP[0]
    deliver_method_issue(job.pk)
    issued = MethodIssue.objects.get(plant=plant, target_date=TOMORROW)
    assert issued.status == "issued"
    assert run_id not in issued.inputs["weather_ids"]
    assert issued.facts.source_run_id != run_id or issued.facts.validities.exists()
    assert facts.source_run_id == run_id
    assert morning.rows().get(pk=prior.pk).inputs == prior.inputs
    for owner, slot in ((plant, issued.slot_at), (morning.plant, prior.slot_at)):
        assert export_inputs(owner, slot)["digests_equal"]


@pytest.mark.parametrize("fixed", [True, False])
def test_withdrawal_repair_is_bounded_and_never_reuses_withdrawn_bytes_or_overwrites_fixed_lead(
    weather: WeatherScenario, fixed: bool
) -> None:
    from pyracast.hosted_weather.settlement import settle_acquisition_attempt
    from pyracast.method_forecasts.weather_feed_planning import delivery_items
    from pyracast.method_forecasts.weather_history_operations import retry_weather_feed
    from tests.support.weather_acquisitions import FIXED

    plant = weather.plant()
    now = weather.clock.now
    feed = weather_feed(
        plant,
        status="stopped",
        recent_entry_complete_at=now,
        entry_complete_at=now,
        forward_cursor=now,
    )
    item = FIXED if fixed else NAMED
    initial = purchase(item, now - HOUR)
    stored = settle_acquisition_attempt(
        initial.token, series(item, now - HOUR), clock=lambda: now - HOUR
    )
    assert stored.stored_run
    withdraw(weather.admin, stored.stored_run.pk, now)
    feed.refresh_from_db()
    assert feed.status == "stopped"
    assert feed.entry_complete_at == now
    assert retry_weather_feed(
        Platform(weather.admin), feed.pk, expected_generation=feed.stop_generation, now=now
    )
    feed.refresh_from_db()
    assert (item in delivery_items(feed, now)) == (not fixed)
    if not fixed:
        weather.slice(feed.pk)
        attempt = WeatherPurchaseAttempt.objects.latest("pk")
        assert (attempt.outcome, attempt.stored_run_id) == ("withdrawn_repeat", None)
        assert not attempt.item.cause
        assert not attempt.item.due_at
        assert item not in delivery_items(feed, now + DAY)
    assert HostedRun.objects.count() == 1
    assert not admissible_runs(Mode.PAID, now).exists()


@pytest.mark.parametrize(
    "survivor", ["none", "complete", "zero", "gap", "null", "wind", "free", "complement"]
)
def test_withdrawal_selection_matrix_preserves_whole_versions_and_validity_rules(
    site: tuple[System, Plant, HostedRun], survivor: str
) -> None:
    system, _, _ = site
    run = held_run(START, fetched_at=NOW - HOUR)
    if survivor != "none":
        other = HostedRun.objects.get(pk=run.pk)
        other.pk = None
        other.version = 2
        if survivor == "free":
            other.mode = "free"
        if survivor in ("null", "wind", "zero"):
            other.ghi = [0.0 if survivor == "zero" else None] * 72
        if survivor == "wind":
            other.dni = other.dhi = other.temperature_2m = [None] * 72
        if survivor in ("gap", "complement"):
            other.dni[10] = None
        seed_hosted_runs([other])
    withdraw(system.admin, run.pk)
    days = (START.date(), START.date() + DAY)
    held = evaluate_held_weather(
        POINT, Mode.PAID, {NAMED: days}, cutoff=WITHDRAW, zone="Europe/Istanbul"
    )[NAMED]
    assert held.ready == (survivor in ("complete", "zero"))
    assert bool(held.days[days[1]].selected) == (
        survivor in ("complete", "zero", "gap", "complement")
    )
    assert not held.buyable(WITHDRAW + DAY)
    assert admissible_runs(Mode.PAID, NOW).filter(pk=run.pk).exists()
    assert not admissible_runs(Mode.PAID, WITHDRAW).filter(pk=run.pk).exists()


def test_concurrent_withdrawal_races_live_writes_facts_reconcile_and_duplicate_confirm(
    site: tuple[System, Plant, HostedRun],
) -> None:
    from pyracast.orchestration.weather_withdrawal import (
        preview_run_withdrawal,
        withdraw_hosted_run,
    )

    system, plant, run = site
    automatic(plant, run)
    access = Platform(system.admin)
    preview = preview_run_withdrawal(access, run.pk, now=WITHDRAW)
    barrier = Barrier(2, timeout=10)

    def confirm() -> bool:
        try:
            barrier.wait()
            withdraw_hosted_run(
                access, run.pk, preview_token=preview.token, reason="Fault", now=WITHDRAW
            )
            return True
        except ConflictError:
            return False
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: confirm(), range(2))) == [False, True]
    assert latest_facts(plant, WITHDRAW) is None


def test_console_withdrawal_and_site_review_en_tr_roles_and_offline_fa1_replay(
    morning: Morning,
) -> None:
    from tests.support.support_visits import operator_in_visit

    morning_version(morning)
    morning.cycle(REFERENCE)
    run_id = HostedRun.objects.first()
    assert run_id
    path = f"/admin/settings/weather/runs/{run_id.pk}/withdraw/"
    client, admin = verified_admin()
    assert client.get(path).status_code == 200
    assert "Hava gözlemini geri çek" in client.get(path, HTTP_ACCEPT_LANGUAGE="tr").content.decode()
    visitor, _ = operator_in_visit(morning.system.tenant)
    assert visitor.get(path).status_code == 403
    member = Client()
    member.force_login(morning.system.member)
    assert member.get(path).status_code in (302, 403)
    withdraw(admin, run_id.pk, REFERENCE)
    assert export_inputs(morning.plant, REFERENCE)["digests_equal"]
