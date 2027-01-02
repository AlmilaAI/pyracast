from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from functools import partial

import pytest

from pyracast.accounts.authorization import Member
from pyracast.background.clock import Clock
from pyracast.background.deadlines import LEASE
from pyracast.epias import EpiasCall, EpiasError, OfficialKgupDay, kgup_day_bounds
from pyracast.metering.final_plans import (
    final_batch,
    final_plan_hours,
    final_units,
    seed_final_plans,
)
from pyracast.metering.market_admission import manual_request, reserve
from pyracast.metering.market_controls import recheck_official_incident
from pyracast.metering.market_priority import PLAN, PUBLICATION
from pyracast.metering.models import (
    OfficialAttempt,
    OfficialEdition,
    OfficialIncident,
    OfficialRequest,
    OfficialResource,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    OfficialSubscription,
)
from pyracast.metering.official_acquisition import (
    Acquisition,
    Scope,
    acquire_final_batch,
    demand,
    recover_expired,
)
from pyracast.metering.official_evidence import UnitIdentity, unit_evidence
from pyracast.metering.official_publication_runtime import (
    run_official_publication,
    seed_official_requests,
)
from pyracast.metering.official_publications import OfficialPublications
from pyracast.metering.official_schedules import (
    collect_official_schedule,
    configure_official_schedule,
    confirm_official_schedule_basis,
    official_schedule_hours,
    revoke_official_schedule,
)
from pyracast.metering.official_subscriptions import eligible_collection_mappings, streams
from pyracast.method_forecasts.as_issued_reads import span_truth
from pyracast.method_forecasts.retrospective_throttle import live_work_open
from pyracast.notifications.forecast_reference import _plan_pins
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.plants.api import OFFICIAL_PLAN_READ, _read_plan_publication
from pyracast.plants.issue_choice import PlanDays
from pyracast.plants.models import MeasurementBasis, Plant
from pyracast.plants.past_start import record_first_day
from pyracast.trash import restore_region, trash_region
from tests.support.domain import NOW, System
from tests.support.job_states import await_official_schedule_publication
from tests.support.mixed_plants import internal
from tests.support.official_schedule import automatic_mapping
from tests.support.official_schedule_jobs import MOVED_UNIT, TODAY, UNIT, Bulk, JobProvider, refused
from tests.support.plan_link import (
    FIRST_DAY,
    LAST_DAY,
    ORGANIZATION,
    OTHER_CODE,
    PLANT_CODE,
    RECONNECT_DAY,
    SECOND_UNIT,
    PlanLinkWorld,
    market_time,
)
from tests.support.plan_link import confirmed_world as confirmed_world
from tests.support.plant_operations import make_plant
from tests.support.series_reads import SeriesReads, local_day, official_day, official_mapping
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)


def test_final_arriving_first_cannot_answer_a_first_plan_request() -> None:
    for contract in ("dpp_first_v1", "dpp_final_v1"):
        resource = OfficialResource.objects.create(
            uevcb_eic=UNIT.uevcb_eic, contract_version=contract, opened_at=NOW
        )
    unit = UnitIdentity(UNIT.organization_id, UNIT.uevcb_id, UNIT.uevcb_eic)
    provider = JobProvider()
    provider.result = Decimal(9)
    answer = provider.first_kgup(unit.organization_id, unit.uevcb_id, TODAY)
    last = Acquisition(Clock(NOW)).acquire(
        Scope.plan(resource, TODAY), "history", lambda: unit_evidence(answer, unit, TODAY), unit
    )
    provider.result = Decimal(2)
    first = OfficialPublications(provider, Acquisition(Clock(NOW)), "history").plan(
        unit, TODAY, None
    )
    assert first is not None
    assert first.payload[0][1] == "2.000000"
    assert last is not None
    assert last.contract_version == "dpp_final_v1"
    assert first.scope_key != last.scope_key


DAY = timedelta(days=1)
YESTERDAY = TODAY - DAY
FINAL = "dpp_final_v1"


def _link(
    system: System, plant: Plant, provider: Bulk, *, both: bool = False
) -> OfficialScheduleMapping:
    return configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=YESTERDAY,
        ends_before=None,
        units=provider.known_units if both else (UNIT,),
        client=provider,
    )


def _first_data(plant: Plant, day: date) -> bytes:
    start, end = kgup_day_bounds(day)
    known = NOW + 10 * DAY
    return repr(
        (
            official_schedule_hours(plant, start, end),
            PlanDays(plant, known, OFFICIAL_PLAN_READ).hours([day]),
            _read_plan_publication(plant, day, day, known),
        )
    ).encode()


def _pending(day: date = YESTERDAY) -> OfficialRequest:
    return OfficialRequest.objects.filter(
        contract_version=FINAL, target_date=day, status="pending"
    ).earliest("pk")


def test_final_history_and_late_correction_leave_first_inputs_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    provider = Bulk()
    mapping = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=TODAY - 2 * DAY,
        ends_before=None,
        units=(UNIT,),
        client=provider,
        measurement_basis=MeasurementBasis.NET_EXPORT,
    )
    provider.result = Decimal(2)
    assert collect_official_schedule(mapping.pk, YESTERDAY, client=provider)
    before = _first_data(plant, YESTERDAY)
    assert b"2.000000" in before
    seed_final_plans(NOW)
    seed_final_plans(NOW)
    assert OfficialRequest.objects.filter(contract_version=FINAL).count() == 2
    for day in (YESTERDAY, TODAY - 2 * DAY):
        assert run_official_publication(_pending(day).pk, now=NOW, client=provider)
    assert provider.sent == [
        {"date": kgup_day_bounds(day)[0].isoformat(), "region": "TR1", "uevcbIds": [841]}
        for day in (YESTERDAY, TODAY - 2 * DAY)
    ]
    hours = final_plan_hours(plant, TODAY - 2 * DAY, TODAY)
    assert len(hours) == 48
    assert hours[0].planned_mwh == 0
    assert hours[1].planned_mwh == 9
    assert hours[0].uevcb_eic == UNIT.uevcb_eic
    assert hours[0].measurement_basis == MeasurementBasis.NET_EXPORT
    seed_final_plans(NOW)
    assert OfficialRequest.objects.filter(contract_version=FINAL).count() == 2
    provider.value = 7
    seed_final_plans(NOW + DAY)
    assert run_official_publication(_pending().pk, now=NOW + DAY, client=provider)
    assert final_plan_hours(plant, YESTERDAY, YESTERDAY)[1].planned_mwh == 7
    assert OfficialEdition.objects.filter(contract_version=FINAL).count() == 3
    assert _first_data(plant, YESTERDAY) == before
    assert revoke_official_schedule(mapping.pk, actor=system.admin)
    assert not final_plan_hours(plant, YESTERDAY, YESTERDAY)


@pytest.mark.parametrize("count", [0, 23])
def test_final_gap_survives_first_success_and_clears_only_on_final(
    monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    system, plant = make_plant(monkeypatch)
    provider = Bulk()
    mapping = _link(system, plant, provider)
    seed_final_plans(NOW)
    assert collect_official_schedule(mapping.pk, YESTERDAY, client=provider)
    provider.count = count
    row = _pending()
    assert not run_official_publication(row.pk, now=NOW, client=provider)
    assert not final_plan_hours(plant, YESTERDAY, YESTERDAY)
    assert collect_official_schedule(mapping.pk, YESTERDAY, client=provider)
    assert OfficialIncident.objects.get(status="open").scope_key == row.scope_key
    provider.count = 24
    assert run_official_publication(row.pk, now=_pending().available_at, client=provider)
    assert OfficialIncident.objects.get().status == "resolved"


@pytest.mark.parametrize(
    "change",
    [
        {"orgId": 32},
        {"uevcbId": 843},
        {"time": "01:00"},
        {"toplam": 1},
        {"date": "2026-01-01T00:00:00+03:00"},
        {},
    ],
)
def test_reject_wrong_owner_unit_duplicate_hybrid_date_or_page(change: dict[str, object]) -> None:
    provider = Bulk()
    provider.change = change
    provider.truncated = not change
    if provider.truncated:
        with pytest.raises(EpiasError):
            provider.final_kgup({841: 31}, YESTERDAY)
    else:
        assert isinstance(provider.final_kgup({841: 31}, YESTERDAY)[841], EpiasError)


def test_partial_batch_rechecks_the_whole_plant_without_mixing_observations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    provider = Bulk()
    _link(system, plant, provider, both=True)
    seed_final_plans(NOW)
    provider.count = 23
    run_official_publication(_pending().pk, now=NOW, client=provider)
    assert not final_plan_hours(plant, YESTERDAY, YESTERDAY)
    assert OfficialEdition.objects.filter(contract_version=FINAL).get().uevcb_id == 999
    provider.count = 24
    row = _pending()
    assert run_official_publication(row.pk, now=row.available_at, client=provider)
    assert [body["uevcbIds"] for body in provider.sent] == [[841, 999], [841, 999]]
    assert len(final_plan_hours(plant, YESTERDAY, YESTERDAY)) == 48
    assert OfficialEdition.objects.filter(contract_version=FINAL).count() == 2


@pytest.mark.parametrize(
    "change", [{"orgId": 32}, {"organizationId": 32}, {"uevcbId": 888}, {"uevcbId": None}]
)
def test_final_quarantine_recheck_isolated_across_workspaces_and_restore(
    monkeypatch: pytest.MonkeyPatch,
    change: dict[str, object],
) -> None:
    provider = Bulk()
    provider.change = change
    system, plant = make_plant(monkeypatch, label="A")
    other, second = make_plant(monkeypatch, label="B")
    for actor, site, unit in ((system.admin, plant, UNIT), (other.admin, second, MOVED_UNIT)):
        configure_official_schedule(
            site.pk,
            actor=actor,
            starts_on=YESTERDAY,
            ends_before=None,
            units=(unit,),
            client=provider,
        )
    seed_final_plans(NOW)
    run_official_publication(_pending().pk, now=NOW, client=provider)
    assert len(provider.sent) == 1
    assert not final_plan_hours(plant, YESTERDAY, YESTERDAY)
    assert {h.uevcb_eic for h in final_plan_hours(second, YESTERDAY, YESTERDAY)} == {
        MOVED_UNIT.uevcb_eic
    }
    alarms = delivery_health(NOW).alarms
    assert alarms["final_plan_incidents"] == 1
    assert "official_schedule_incidents" not in alarms
    row = _pending()
    assert row.available_at >= NOW + timedelta(hours=1)
    provider.change = {}
    assert run_official_publication(row.pk, now=row.available_at, client=provider)
    assert "final_plan_incidents" not in delivery_health(row.available_at).alarms
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    assert not final_plan_hours(plant, YESTERDAY, YESTERDAY)
    restore_region(Member(system.member), system.tenant.pk, system.region.pk)
    seed_final_plans(NOW)
    assert len(final_plan_hours(plant, YESTERDAY, YESTERDAY)) == 24
    assert not official_schedule_hours(plant, *kgup_day_bounds(YESTERDAY))


def test_final_recovery_honors_live_work_rate_limit_lease_and_revocation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    provider = Bulk()
    mapping = _link(system, plant, provider)
    seed_final_plans(NOW)
    row = _pending()
    assert not run_official_publication(
        row.pk, now=NOW, client=provider, extra_live_due=lambda *_: True
    )
    assert not provider.sent
    provider.error = refused("plan", 429)
    assert not run_official_publication(row.pk, now=NOW, client=provider)
    assert not run_official_publication(row.pk, now=NOW, client=provider)
    assert len(provider.sent) == 1
    provider.error = None
    later = _pending().available_at + timedelta(minutes=1)
    provider.before_reply = lambda: recover_expired(later + 2 * LEASE)
    assert not run_official_publication(row.pk, now=later, client=provider)
    assert not OfficialEdition.objects.filter(contract_version=FINAL).exists()

    def revoke() -> None:
        assert revoke_official_schedule(mapping.pk, actor=system.admin)

    provider.before_reply = revoke
    assert not run_official_publication(row.pk, now=later + 3 * LEASE, client=provider)
    assert not run_official_publication(row.pk, now=later + 4 * LEASE, client=provider)
    assert len(provider.sent) == 3
    assert not OfficialEdition.objects.filter(contract_version=FINAL).exists()


def test_final_keeps_forecast_comparison_sale_and_mail_plan_inputs_byte_equal(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    read.issue(-1, issued_at=NOW - 2 * DAY, power_mw=12)
    read.meter(-1, energy_mwh=10)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT, first_offset=-1)
    official_day(read, mapping, -1)
    day = YESTERDAY.isoformat()

    def outputs() -> list[bytes]:
        result = []
        for route, query in (
            ("forecast", {"date": day, "resolution_minutes": "60"}),
            ("performance", {"start_date": day, "end_date": day}),
        ):
            response = read.client.get(read.path(route), query)
            assert response.status_code == 200, response.content
            result.append(response.content)
        plans = span_truth(read.plant, YESTERDAY, YESTERDAY, NOW).plans
        pins = _plan_pins(
            read.plant, YESTERDAY, NOW, MeasurementBasis.NET_EXPORT, include_published=True
        )
        assert plans
        assert pins["published"]
        return [*result, repr(plans).encode(), repr(pins).encode()]

    before = outputs()
    seed_final_plans(NOW)
    provider = Bulk()
    provider.org = 17
    assert run_official_publication(_pending().pk, now=NOW, client=provider)
    assert final_plan_hours(read.plant, YESTERDAY, YESTERDAY)
    assert outputs() == before


def test_2027_nonpublication_does_not_use_the_final_plan(series_reads: SeriesReads) -> None:
    read = series_reads
    day = date(2027, 1, 1)
    now = NOW + (day - TODAY) + 3 * DAY
    mapping = official_mapping(
        read, MeasurementBasis.NET_EXPORT, first_offset=(day - local_day(0)).days
    )
    job = OfficialScheduleJob.objects.create(
        mapping=mapping, target_date=day, available_at=now - 2 * DAY
    )
    await_official_schedule_publication(job, now=now, competing=(), expect_next=None)
    before = _read_plan_publication(read.plant, day, day, now)
    assert before.unpublished_days == {day}
    provider = Bulk()
    provider.org = 17
    seed_final_plans(now)
    assert run_official_publication(_pending(day).pk, now=now, client=provider)
    assert final_plan_hours(read.plant, day, day)
    assert _read_plan_publication(read.plant, day, day, now) == before


def test_final_history_uses_console_start_and_yields_to_first_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    provider = Bulk()
    first = date(2026, 1, 1)
    now = NOW + (date(2027, 1, 1) - TODAY)
    seed_final_plans(now)
    configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=first - DAY,
        ends_before=None,
        units=(UNIT,),
        client=provider,
    )
    assert not live_work_open(now)
    seed_final_plans(now)
    assert not live_work_open(now)
    held = OfficialRequest.objects.filter(contract_version=FINAL)
    assert held.count() == 200
    seed_final_plans(now)
    assert held.count() == 365
    assert held.earliest("target_date").target_date == first
    seed_official_requests(now)
    daily = OfficialRequest.objects.get(purpose="daily")
    assert daily.contract_version == "dpp_first_v1"
    assert not run_official_publication(_pending(first).pk, now=now, client=provider)
    assert reserve(now) == (PUBLICATION, daily.pk)
    assert run_official_publication(daily.pk, now=now, client=provider)
    assert record_first_day(system.admin, first + DAY, expected=0)
    assert not run_official_publication(_pending(first).pk, now=now, client=provider)
    assert not provider.sent
    assert reserve(now) == (PUBLICATION, held.latest("target_date").pk)


def test_disjoint_final_rechecks_do_not_form_one_plant_day(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    provider = Bulk()
    _link(system, plant, provider, both=True)
    seed_final_plans(NOW)
    provider.count = 23
    run_official_publication(_pending().pk, now=NOW, client=provider)
    second = streams(FINAL).get(uevcb_eic=MOVED_UNIT.uevcb_eic)
    separate = demand(Scope.plan(second, YESTERDAY), NOW, "history", refresh=True)
    assert run_official_publication(separate.pk, now=NOW, client=provider)
    provider.count = 24
    provider.change = {"orgId": 31}
    assert run_official_publication(_pending().pk, now=_pending().available_at, client=provider)
    assert len(final_plan_hours(plant, YESTERDAY, YESTERDAY)) == 48


def test_bulk_refuses_too_many_ids_and_conflicting_owners() -> None:
    provider = Bulk()
    with pytest.raises(EpiasError, match="invalid_epias_schedule_identity"):
        provider.final_kgup(dict.fromkeys(range(1, 202), 31), YESTERDAY)
    assert not provider.sent
    provider.org = None
    provider.count = 25
    assert isinstance(provider.final_kgup({841: 31}, YESTERDAY)[841], EpiasError)
    provider.org = 31
    provider.count = 24
    provider.change = {"organizationId": 32}
    assert isinstance(provider.final_kgup({841: 31}, YESTERDAY)[841], EpiasError)


def test_final_cannot_mix_separate_unit_reads_or_ignore_a_new_dated_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    provider = Bulk()
    mapping = _link(system, plant, provider, both=True)
    seed_final_plans(NOW)
    assert run_official_publication(_pending().pk, now=NOW, client=provider)
    assert len(final_plan_hours(plant, YESTERDAY, YESTERDAY)) == 48
    unit = UnitIdentity(31, 841, UNIT.uevcb_eic)
    last = streams(FINAL).get(uevcb_eic=UNIT.uevcb_eic)
    answer = provider.first_kgup(31, 841, YESTERDAY)
    Acquisition(Clock(NOW), refresh=True).acquire(
        Scope.plan(last, YESTERDAY), "history", lambda: unit_evidence(answer, unit, YESTERDAY), unit
    )
    assert len(final_plan_hours(plant, YESTERDAY, YESTERDAY)) == 48
    changed = replace(unit, uevcb_id=123)
    assert OfficialPublications(provider, Acquisition(Clock(NOW)), "history").plan(
        changed, YESTERDAY, None
    )
    assert not final_plan_hours(plant, YESTERDAY, YESTERDAY)
    assert not mapping.receipts.exists()


def test_internal_first_plans_come_before_final_history(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    internal(system, plant)
    provider = Bulk()
    mapping = _link(system, plant, provider)
    seed_final_plans(NOW)
    job = OfficialScheduleJob.objects.create(
        mapping=mapping, target_date=YESTERDAY, available_at=NOW
    )
    assert reserve(NOW) == (PLAN, job.pk)


def test_final_rechecks_meter_basis_and_splits_large_fleets_on_plant_boundaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("pyracast.metering.final_plans.FINAL_PLAN_BATCH", 1)
    system, plant = make_plant(monkeypatch)
    mapping = automatic_mapping(system, plant, YESTERDAY, NOW, unit=UNIT)
    other, second = make_plant(monkeypatch, label="B")
    automatic_mapping(other, second, YESTERDAY, NOW, unit=MOVED_UNIT)
    seed_final_plans(NOW)
    provider = Bulk()
    for _ in range(2):
        assert run_official_publication(_pending().pk, now=NOW, client=provider)
    assert sorted(body["uevcbIds"] for body in provider.sent) == [[841], [999]]
    assert final_plan_hours(plant, YESTERDAY, YESTERDAY)[0].measurement_basis is None
    confirm_official_schedule_basis(
        mapping.pk,
        actor=system.admin,
        starts_on=YESTERDAY,
        measurement_basis=MeasurementBasis.NET_EXPORT,
    )
    assert (
        final_plan_hours(plant, YESTERDAY, YESTERDAY)[0].measurement_basis
        == MeasurementBasis.NET_EXPORT
    )


@pytest.mark.parametrize("size", [2, 3])
def test_ambiguous_unit_number_cannot_assign_another_plants_output(
    monkeypatch: pytest.MonkeyPatch,
    size: int,
) -> None:
    provider = Bulk()
    for label, unit in (
        ("A", UNIT),
        ("B", replace(MOVED_UNIT, uevcb_id=841)),
        ("C", replace(MOVED_UNIT, uevcb_eic="40W000000000444Z")),
    )[:size]:
        system, plant = make_plant(monkeypatch, label=label)
        automatic_mapping(system, plant, YESTERDAY, NOW, unit=unit)
    seed_final_plans(NOW)
    run_official_publication(_pending().pk, now=NOW, client=provider)
    assert [body["uevcbIds"] for body in provider.sent] == ([[999]] if size == 3 else [])
    assert OfficialIncident.objects.filter(kind="identity_broken").count() == 2
    assert len(final_plan_hours(plant, YESTERDAY, YESTERDAY)) == (24 if size == 3 else 0)


def test_contradicted_manual_link_stays_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    automatic_mapping(system, plant, TODAY - 2 * DAY, NOW, unit=UNIT)
    provider = Bulk()
    mapping = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=TODAY - 2 * DAY,
        ends_before=None,
        units=(UNIT,),
        client=provider,
    )
    seed_final_plans(NOW)
    assert run_official_publication(_pending().pk, now=NOW, client=provider)
    provider.changed_days.add(YESTERDAY)
    with pytest.raises(EpiasError, match="identity_mismatch"):
        collect_official_schedule(mapping.pk, YESTERDAY, client=provider)
    assert not final_units(YESTERDAY)
    assert not final_plan_hours(plant, YESTERDAY, YESTERDAY)


@pytest.mark.parametrize("count", [0, 24])
def test_unpublished_final_stops_after_late_check(
    monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    system, plant = make_plant(monkeypatch)
    provider = Bulk()
    mapping = _link(system, plant, provider)
    provider.count = count
    provider.empty = True
    for at in (NOW, NOW + DAY):
        seed_final_plans(at)
        run_official_publication(_pending().pk, now=at, client=provider)
        assert not OfficialIncident.objects.exists()
        assert not final_plan_hours(plant, YESTERDAY, YESTERDAY)
    seed_final_plans(NOW + 2 * DAY)
    attempts = OfficialAttempt.objects.filter(
        request__target_date=YESTERDAY, request__contract_version=FINAL
    )
    assert list(attempts.values_list("status", flat=True)) == ["unpublished"] * 2
    assert not OfficialRequest.objects.filter(target_date=YESTERDAY, status="pending").exists()
    assert collect_official_schedule(mapping.pk, YESTERDAY, client=provider)
    seed_final_plans(NOW + 2 * DAY)
    run_official_publication(_pending().pk, now=NOW + 2 * DAY, client=provider)
    assert OfficialIncident.objects.get(status="open").last_error == "unpublished_data"


def test_partial_late_check_keeps_newest_complete_call(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    provider = Bulk()
    mapping = _link(system, plant, provider, both=True)
    assert collect_official_schedule(mapping.pk, YESTERDAY, client=provider)
    seed_final_plans(NOW)
    assert run_official_publication(_pending().pk, now=NOW, client=provider)
    earlier = final_plan_hours(plant, YESTERDAY, YESTERDAY)
    assert len(earlier) == 48
    provider.value = 5
    provider.count = 0
    seed_final_plans(NOW + DAY)
    run_official_publication(_pending().pk, now=NOW + DAY, client=provider)
    assert final_plan_hours(plant, YESTERDAY, YESTERDAY) == earlier
    provider.count = 24
    assert run_official_publication(_pending().pk, now=_pending().available_at, client=provider)
    assert {h.planned_mwh for h in final_plan_hours(plant, YESTERDAY, YESTERDAY)} == {0, 5}


@pytest.mark.parametrize("failure", [403, 400, 500, "timeout", "page"])
def test_one_final_probe_for_the_entire_backlog(
    monkeypatch: pytest.MonkeyPatch, failure: int | str
) -> None:
    system, plant = make_plant(monkeypatch)
    provider = Bulk()
    automatic_mapping(system, plant, TODAY - 20 * DAY, NOW, unit=UNIT)
    seed_final_plans(NOW)
    backlog = OfficialRequest.objects.filter(contract_version=FINAL)
    assert backlog.count() == 20
    if isinstance(failure, int):
        provider.error = refused("plan", failure)
    elif failure == "timeout":
        provider.error = EpiasError(
            "epias_request_failed", call=EpiasCall.PLAN, transport="timeout"
        )
    else:
        provider.truncated = True
    at = NOW
    for index, hours in enumerate([1, 6, 24, 24], 1):
        probe = _pending()
        assert reserve(at) == (PUBLICATION, probe.pk)
        assert not run_official_publication(probe.pk, now=at, client=provider)
        assert len(provider.sent) == index
        assert OfficialIncident.objects.filter(status="open").count() == 1
        assert not backlog.exclude(status="pending").exists()
        earliest = at + timedelta(hours=hours)
        assert not backlog.filter(available_at__lt=earliest).exists()
        before = earliest - timedelta(minutes=1)
        seed_final_plans(before)
        assert not backlog.filter(available_at__lt=earliest).exists()
        assert not run_official_publication(
            backlog.earliest("target_date").pk, now=before, client=provider
        )
        at = backlog.latest("available_at").available_at
    provider.error = None
    provider.truncated = False
    for day in (YESTERDAY, TODAY - 20 * DAY):
        assert run_official_publication(_pending(day).pk, now=at, client=provider)
        assert len(final_plan_hours(plant, day, day)) == 24
    assert len(provider.sent) == 6
    assert not OfficialIncident.objects.filter(status="open").exists()


def test_standing_final_fault_does_not_hide_first_plan_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.template.loader import render_to_string
    from django.utils.translation import override

    from pyracast.orchestration.delivery_health import DISPATCH_LAG, Window
    from pyracast.orchestration.fault_observation import observation
    from pyracast.orchestration.standing_faults import LASTING, acknowledge, record
    from pyracast.platform_admin.operations_page import operations_context

    system, plant = make_plant(monkeypatch)
    provider = Bulk()
    _link(system, plant, provider)
    seed_final_plans(NOW)
    provider.change = {"orgId": 55}
    assert not run_official_publication(_pending().pk, now=NOW, client=provider)

    def notices(elapsed: timedelta) -> set[str]:
        at = NOW + elapsed
        window = Window(at, DISPATCH_LAG)
        seen = observation(delivery_health(at, window=window), window)
        result: set[str] = set()
        for notice in record(seen, at):
            acknowledge(notice.number, at, ended=notice.ended)
            result.update(notice.faults)
        return result

    notices(timedelta())
    assert "final_plan_incidents" in notices(LASTING)
    provider.error = EpiasError("invalid_epias_schema", call=EpiasCall.PLAN, received=True)
    unit = UnitIdentity(31, 841, UNIT.uevcb_eic)
    with pytest.raises(EpiasError, match="invalid_epias_schema"):
        OfficialPublications(provider, Acquisition(Clock(NOW + LASTING)), "history").plan(
            unit, YESTERDAY, None
        )
    notices(LASTING)
    alerts = notices(2 * LASTING)
    assert "official_schedule_incidents" in alerts
    assert "final_plan_incidents" not in alerts
    with override("en"):
        page = render_to_string("admin/workspace/official_operations.html", operations_context())
        for label in ("First KGÜP", "Final KGÜP"):
            assert page.count(f"{label} · {UNIT.uevcb_eic}") == 2


def test_late_request_cannot_bypass_stream_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    provider = Bulk()
    _link(system, plant, provider, both=True)
    seed_final_plans(NOW)
    provider.error = refused("plan", 403)
    assert not run_official_publication(_pending().pk, now=NOW, client=provider)
    incident = OfficialIncident.objects.get()
    assert not recheck_official_incident(incident.pk, actor=system.admin, now=NOW)
    later = NOW + timedelta(minutes=16)
    resource = streams(FINAL).get(uevcb_eic=UNIT.uevcb_eic)
    late = demand(Scope.plan(resource, YESTERDAY - DAY), later, "history")
    assert not run_official_publication(late.pk, now=later, client=provider)
    late.refresh_from_db()
    assert late.available_at == _pending().available_at
    assert len(provider.sent) == 1
    provider.error = None
    seed_official_requests(later)
    first_plans = OfficialRequest.objects.filter(purpose="daily").order_by("pk")
    assert first_plans.count() == 2
    for first in first_plans:
        assert reserve(later) == (PUBLICATION, first.pk)
        assert run_official_publication(first.pk, now=later, client=provider)
    assert OfficialIncident.objects.get().status == "open"
    provider.count = 0
    run_official_publication(_pending().pk, now=late.available_at, client=provider)
    assert not OfficialIncident.objects.filter(status="open").exists()
    assert not final_plan_hours(plant, YESTERDAY, YESTERDAY)


def test_final_revision_conflict_recovers_without_manual_recheck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    provider = Bulk()
    _link(system, plant, provider)
    seed_final_plans(NOW)
    provider.revision = "one"

    def revised(*args: object, **kwargs: object) -> dict[int, OfficialKgupDay]:
        return {841: provider.first_kgup(31, 841, YESTERDAY)}

    monkeypatch.setattr(provider, "final_kgup", revised)
    assert run_official_publication(_pending().pk, now=NOW, client=provider)
    seed_final_plans(NOW + DAY)
    provider.result = Decimal(2)
    assert not run_official_publication(_pending().pk, now=NOW + DAY, client=provider)
    assert OfficialIncident.objects.get().kind == "revision_conflict"
    assert _pending().available_at >= NOW + DAY + timedelta(hours=1)
    provider.revision = "two"
    assert run_official_publication(_pending().pk, now=_pending().available_at, client=provider)
    assert OfficialIncident.objects.get().status == "resolved"
    assert final_plan_hours(plant, YESTERDAY, YESTERDAY)[0].planned_mwh == 2


def test_retry_omits_unpublished_sibling_after_late_check(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    provider = Bulk()
    _link(system, plant, provider, both=True)
    seed_final_plans(NOW + DAY)
    provider.count = 0
    provider.change = {"orgId": 32}
    run_official_publication(_pending().pk, now=NOW + DAY, client=provider)
    assert _pending().scope_params["uevcb_eic"] == MOVED_UNIT.uevcb_eic
    provider.change = {}
    assert run_official_publication(_pending().pk, now=_pending().available_at, client=provider)
    assert [body["uevcbIds"] for body in provider.sent] == [[841, 999], [999]]
    assert not final_plan_hours(plant, YESTERDAY, YESTERDAY)


def test_foreign_unit_does_not_turn_an_unpublished_sibling_into_an_incident(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    provider = Bulk()
    _link(system, plant, provider, both=True)
    seed_final_plans(NOW)
    provider.count = 0
    provider.change = {"uevcbId": 888}
    run_official_publication(_pending().pk, now=NOW, client=provider)
    assert (
        OfficialIncident.objects.get().resource_id
        == streams(FINAL).get(uevcb_eic=MOVED_UNIT.uevcb_eic).pk
    )
    assert OfficialAttempt.objects.get(status="unpublished").uevcb_id == 841


def test_final_without_first_plan_records_earlier_org_and_closes_waiting_incident(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    provider = Bulk()
    past = TODAY - 3 * DAY
    configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=past,
        ends_before=None,
        units=(UNIT,),
        client=provider,
    )
    seed_final_plans(NOW)
    assert run_official_publication(_pending(YESTERDAY).pk, now=NOW, client=provider)
    # Reach the waiting incident state on an older day through a real failed turn before healing.
    provider.change = {"orgId": 55}
    assert not run_official_publication(_pending(past).pk, now=NOW, client=provider)
    incident = OfficialIncident.objects.get(status="open")
    assert incident.kind == "identity_broken"
    assert incident.last_error == "epias_schedule_identity_mismatch"
    waiting = _pending(past)

    provider.org = 12557
    provider.change = {}
    assert run_official_publication(waiting.pk, now=waiting.available_at, client=provider)

    edition = OfficialEdition.objects.get(contract_version=FINAL, target_date=past)
    attempt = OfficialAttempt.objects.get(request=waiting, status="succeeded")
    resource = streams(FINAL).get(uevcb_eic=UNIT.uevcb_eic)
    incident.refresh_from_db()
    assert edition.organization_id == 12557
    assert edition.uevcb_id == UNIT.uevcb_id
    assert attempt.organization_id == 12557
    assert resource.last_org_id == UNIT.organization_id
    assert incident.status == "resolved"
    assert incident.resolved_by_edition_id == edition.pk
    assert incident.resolved_by_attempt_id == attempt.pk
    hours = final_plan_hours(plant, past, past)
    assert len(hours) == 24
    assert hours[1].planned_mwh == 9
    assert "final_plan_incidents" not in delivery_health(waiting.available_at).alarms
    seed_final_plans(NOW + DAY)
    assert not OfficialRequest.objects.filter(
        contract_version=FINAL, target_date=past, status="pending"
    ).exists()


def test_final_keeps_strict_org_check_when_first_plan_named_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    provider = Bulk()
    mapping = _link(system, plant, provider)
    assert collect_official_schedule(mapping.pk, YESTERDAY, client=provider)
    seed_final_plans(NOW)
    provider.org = 12557
    assert not run_official_publication(_pending().pk, now=NOW, client=provider)
    incident = OfficialIncident.objects.get(status="open")
    assert incident.kind == "identity_broken"
    assert incident.last_error == "epias_schedule_identity_mismatch"
    assert not final_plan_hours(plant, YESTERDAY, YESTERDAY)


def test_final_reader_rejects_earlier_org_once_first_plan_names_different_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    provider = Bulk()
    mapping = _link(system, plant, provider)
    seed_final_plans(NOW)
    provider.org = 12557
    assert run_official_publication(_pending().pk, now=NOW, client=provider)
    assert len(final_plan_hours(plant, YESTERDAY, YESTERDAY)) == 24
    assert collect_official_schedule(mapping.pk, YESTERDAY, client=provider)
    assert not final_plan_hours(plant, YESTERDAY, YESTERDAY)


def test_bulk_without_dated_org_checks_single_org_and_refuses_split_missing_or_foreign(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = Bulk()
    provider.org = 12557
    day = provider.final_kgup({841: None}, YESTERDAY)[841]
    assert isinstance(day, OfficialKgupDay)
    assert day.organization_id == 12557
    assert len(day.hours) == 24

    provider.count = 0
    empty = provider.final_kgup({841: None}, YESTERDAY)[841]
    assert isinstance(empty, OfficialKgupDay)
    assert empty.organization_id is None
    assert empty.hours == ()

    provider.count = 24
    cases: tuple[tuple[dict[str, object], str], ...] = (
        ({"orgId": 31}, "epias_schedule_identity_mismatch"),
        ({"organizationId": 31}, "epias_schedule_identity_mismatch"),
        ({"uevcbId": 888}, "epias_official_schedule_partial"),
    )
    for change, code in cases:
        provider.change = change
        refused_day = provider.final_kgup({841: None}, YESTERDAY)[841]
        assert isinstance(refused_day, EpiasError)
        assert str(refused_day) == code

    provider.change = {}
    provider.org = None
    missing_org = provider.final_kgup({841: None}, YESTERDAY)[841]
    assert isinstance(missing_org, EpiasError)
    assert str(missing_org) == "invalid_epias_schema"

    system, plant = make_plant(monkeypatch)
    _link(system, plant, provider)
    seed_final_plans(NOW)
    nameless = replace(day, organization_id=None)
    monkeypatch.setattr(provider, "final_kgup", lambda *args, **kwargs: {841: nameless})
    assert not run_official_publication(_pending().pk, now=NOW, client=provider)
    assert OfficialIncident.objects.get(status="open").kind == "identity_broken"
    assert not OfficialEdition.objects.filter(contract_version=FINAL).exists()


def test_final_unpublished_without_first_plan_records_earlier_org_on_null_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    provider = Bulk()
    _link(system, plant, provider)
    seed_final_plans(NOW)
    provider.org = 12557
    provider.empty = True
    assert run_official_publication(_pending().pk, now=NOW, client=provider)
    edition = OfficialEdition.objects.get(contract_version=FINAL)
    attempt = OfficialAttempt.objects.get(request__contract_version=FINAL)
    assert edition.organization_id == 12557
    assert edition.payload == []
    assert attempt.organization_id == 12557
    assert attempt.status == "unpublished"
    assert not final_plan_hours(plant, YESTERDAY, YESTERDAY)


def test_stored_plans_survive_disconnect_and_pending_verification(
    confirmed_world: PlanLinkWorld,
) -> None:
    world = confirmed_world
    world.clock.at(market_time(RECONNECT_DAY, 11))
    seed_final_plans(world.clock.now)
    provider = Bulk()
    provider.org = ORGANIZATION
    with manual_request(world.operator.pk) as (token, clock):
        assert acquire_final_batch(
            final_batch(FIRST_DAY, world.clock.now),
            provider,
            token,
            clock,
            clock.started + 30,
            lambda: final_units(FIRST_DAY),
        )
    hours = final_plan_hours(world.plant, FIRST_DAY, FIRST_DAY)
    assert len(hours) == 24
    assert hours[0].measurement_basis == MeasurementBasis.NET_EXPORT
    for change in (world.disconnect, world.reconnect):
        change()
        first = official_schedule_hours(world.plant, *kgup_day_bounds(FIRST_DAY))
        assert len(first) == 24
        assert first[0].matches_meter
        assert not eligible_collection_mappings().filter(plant=world.plant).exists()
        assert set(final_units(FIRST_DAY)) == {UNIT.uevcb_eic}
        assert final_plan_hours(world.plant, FIRST_DAY, FIRST_DAY) == hours


def test_final_collects_earlier_ended_link_once_and_excludes_revoked(
    confirmed_world: PlanLinkWorld,
) -> None:
    world = confirmed_world
    world.clock.at(market_time(RECONNECT_DAY, 11))
    world.remove_code()
    world.save_code(OTHER_CODE)
    world.look_up()
    world.remove_code()
    world.save_code(PLANT_CODE)
    world.look_up()
    world.discover()
    earlier, current = OfficialScheduleMapping.objects.filter(plant=world.plant).order_by(
        "starts_on"
    )
    assert earlier.ends_before == RECONNECT_DAY
    assert current.starts_on == RECONNECT_DAY
    assert list(eligible_collection_mappings().filter(plant=world.plant)) == [current]
    assert len(official_schedule_hours(world.plant, *kgup_day_bounds(FIRST_DAY))) == 24

    world.clock.at(market_time(LAST_DAY, 11))
    seed_final_plans(world.clock.now)
    seed_final_plans(world.clock.now)
    requests = OfficialRequest.objects.filter(
        contract_version=FINAL, target_date__in=(FIRST_DAY, RECONNECT_DAY)
    )
    assert sorted(requests.values_list("target_date", flat=True)) == [FIRST_DAY, RECONNECT_DAY]
    provider = Bulk()
    provider.org = ORGANIZATION
    for day in (FIRST_DAY, RECONNECT_DAY):
        with manual_request(world.operator.pk) as (token, clock):
            assert acquire_final_batch(
                final_batch(day, world.clock.now),
                provider,
                token,
                clock,
                clock.started + 30,
                partial(final_units, day),
            )
    hours = final_plan_hours(world.plant, FIRST_DAY, RECONNECT_DAY)
    assert len(hours) == 48
    assert hours[0].measurement_basis == MeasurementBasis.NET_EXPORT
    before = OfficialRequest.objects.filter(contract_version=FINAL).count()
    seed_final_plans(world.clock.now)
    assert OfficialRequest.objects.filter(contract_version=FINAL).count() == before

    assert revoke_official_schedule(earlier.pk, actor=world.operator)
    assert not final_units(FIRST_DAY)
    assert not final_units(RECONNECT_DAY)
    assert not final_plan_hours(world.plant, FIRST_DAY, RECONNECT_DAY)


def test_final_enrolls_ended_link_unit_and_skips_revoked_link(
    confirmed_world: PlanLinkWorld,
) -> None:
    world = confirmed_world
    world.server.plant_units(PLANT_CODE, (ORGANIZATION, *SECOND_UNIT))
    world.operator_reconnect(11, RECONNECT_DAY)
    world.discover()
    earlier, current = OfficialScheduleMapping.objects.filter(plant=world.plant).order_by(
        "starts_on"
    )
    assert earlier.ends_before == RECONNECT_DAY
    assert list(eligible_collection_mappings().filter(plant=world.plant)) == [current]

    world.clock.at(market_time(LAST_DAY, 11))
    seed_final_plans(world.clock.now)
    assert OfficialSubscription.objects.filter(
        mapping=earlier, resource__contract_version=FINAL, active=True
    ).exists()
    assert not OfficialSubscription.objects.filter(
        mapping=earlier, resource__contract_version="dpp_first_v1", active=True
    ).exists()
    assert set(streams(FINAL).values_list("uevcb_eic", flat=True)) == {
        UNIT.uevcb_eic,
        SECOND_UNIT[1],
    }
    provider = Bulk()
    provider.org = ORGANIZATION
    for day in (FIRST_DAY, RECONNECT_DAY):
        with manual_request(world.operator.pk) as (token, clock):
            assert acquire_final_batch(
                final_batch(day, world.clock.now),
                provider,
                token,
                clock,
                clock.started + 30,
                partial(final_units, day),
            )
    assert {h.uevcb_eic for h in final_plan_hours(world.plant, FIRST_DAY, FIRST_DAY)} == {
        UNIT.uevcb_eic
    }
    assert {h.uevcb_eic for h in final_plan_hours(world.plant, RECONNECT_DAY, RECONNECT_DAY)} == {
        SECOND_UNIT[1]
    }

    assert revoke_official_schedule(earlier.pk, actor=world.operator)
    seed_final_plans(world.clock.now + DAY)
    assert not final_units(FIRST_DAY)
    assert set(final_units(RECONNECT_DAY)) == {SECOND_UNIT[1]}
    assert len(final_plan_hours(world.plant, RECONNECT_DAY, RECONNECT_DAY)) == 24
    assert not OfficialRequest.objects.filter(
        contract_version=FINAL, target_date=FIRST_DAY, status="pending"
    ).exists()
