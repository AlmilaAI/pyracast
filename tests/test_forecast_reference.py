from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from threading import Event
from typing import Any, cast

import pytest
from django.db import OperationalError, connection, transaction

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, SupportVisit, WorkspaceRole
from pyracast.epias import TIMEZONE
from pyracast.incidents.models import (
    IncidentRevision,
    OutageCandidate,
    OutageCandidateKind,
    OutageReviewStatus,
    StopDecision,
)
from pyracast.incidents.operations import save_incident
from pyracast.metering.models import (
    EpiasConnection,
    OfficialScheduleBasis,
    OfficialScheduleHour,
    OfficialScheduleMapping,
)
from pyracast.metering.official_schedule_knowledge import record_knowledge
from pyracast.method_forecasts import runtime
from pyracast.method_forecasts.kgup_reads import kgup_forecast_days
from pyracast.method_forecasts.models import MethodCheck, MethodSlotJob, SlotStatus
from pyracast.method_forecasts.part_out import WHOLE_PLANT, DayWithoutLosses
from pyracast.plants.capacity import Values
from pyracast.plants.models import (
    GridLevel,
    LicenceKind,
    MeasurementBasis,
    MethodIssue,
    Plant,
    PlantConfiguration,
    PlantRegime,
    RegimeOrigin,
    SellerKind,
)
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.plan_source import files_plan
from pyracast.plants.regime import RegimeRow, plant_regime, record_regime
from pyracast.shared_correction.part_out import WholeHour, WholePlantDay
from tests.support.approvals import approve_region
from tests.support.domain import make_system, plant_today
from tests.support.filed_plans import HOUR, filed_url, record_for, signed_in
from tests.support.invariants import stored_again
from tests.support.method_email import TODAY, TOMORROW, enroll_reminder, issue
from tests.support.method_email import local_mail as local_mail
from tests.support.method_issues import enroll, pending_slot
from tests.support.notifications import SLOT
from tests.support.official_schedule import automatic_mapping, record_basis, stored_snapshot
from tests.support.production_changes import provider as production_provider
from tests.support.provisional_measurements import acquisition as meter_acquisition
from tests.support.sites import submit_site
from tests.support.support_visits import operator_in_visit, support_headers
from tests.support.updated_forecast_mail import (
    CHANGE,
    MINUTE,
    SECOND,
    Morning,
    lowered_version,
    mail_plant,
)
from tests.support.updated_forecast_mail import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)

EPS = datetime.resolution
READY = SLOT - 8 * MINUTE
CLOSE = SLOT + 6 * HOUR + 30 * MINUTE
INTRADAY_OPEN = SLOT + 9 * HOUR
MIDNIGHT = datetime.combine(TOMORROW, time.min, TIMEZONE)
YESTERDAY = TODAY - timedelta(days=1)


def _slot(plant: Plant, slot_at: datetime) -> MethodSlotJob:
    existing = MethodSlotJob.objects.filter(plant=plant, slot_at=slot_at).first()
    if existing is not None:
        return existing
    return pending_slot(plant, slot_at)


def _record_check(row: MethodIssue, finished_at: datetime | None = None) -> MethodCheck:
    at = finished_at or row.issued_at
    job = _slot(row.plant, row.reference_at)
    return MethodCheck.objects.create(
        job=job,
        check_at=at,
        started_at=at,
        finished_at=at,
        runs=[],
        issued=[
            {"day": row.target_date.isoformat(), "label": row.slot_at.astimezone(UTC).isoformat()}
        ],
        late_days=[],
        meter_day_complete=True,
    )


def _publish(
    site: Morning,
    at: datetime,
    power: float = 50,
    *,
    finished_at: datetime | None = None,
    **kwargs: Any,
) -> MethodIssue:
    row = site.publish(at, power, **kwargs)
    _record_check(row, finished_at or at)
    return row


def page(
    site: Morning,
    at: datetime,
    minutes: int = 60,
    *,
    day: date = TOMORROW,
    actor: Any = None,
) -> dict[str, Any]:
    site.at(at)
    path = filed_url(site.facts.plant).replace("filed-plan/", "forecast/")
    client = signed_in(actor or site.system.member)
    response = client.get(path, {"date": day.isoformat(), "resolution_minutes": str(minutes)})
    assert response.status_code == 200, response.content
    return cast(dict[str, Any], response.json())


def reference(
    site: Morning,
    at: datetime,
    kind: str,
    stamp: datetime,
    minutes: int = 60,
    *,
    day: date = TOMORROW,
) -> dict[int, float | None]:
    data = page(site, at, minutes, day=day)
    ref = data["reference"]
    assert ref is not None
    assert ref["kind"] == kind
    assert datetime.fromisoformat(ref["at"]) == stamp
    return {
        datetime.fromisoformat(row["start"]).astimezone(TIMEZONE).hour: row["energy_mwh"]
        for row in ref["hours"]
    }


def _official_plan(
    site: Morning,
    at: datetime,
    *,
    day: date = TOMORROW,
    basis: str | None = None,
    energy: Decimal = Decimal(7),
    hours: range = range(24),
    mapping: OfficialScheduleMapping | None = None,
) -> OfficialScheduleMapping:
    site.at(at)
    plant = site.facts.plant
    if mapping is None:
        mapping = automatic_mapping(site.system, plant, day, at)
    config = plant.current_configuration
    assert config
    record_basis(
        OfficialScheduleBasis.objects.create(
            mapping=mapping,
            starts_on=day,
            confirmed_by=site.system.admin,
            measurement_basis=basis or config.measurement_basis,
            confirmed_at=at,
        )
    )
    snapshot = stored_snapshot(mapping, day, at)
    day_midnight = datetime.combine(day, time.min, TIMEZONE)
    OfficialScheduleHour.objects.bulk_create(
        OfficialScheduleHour(
            snapshot=snapshot, interval_start=day_midnight + i * HOUR, planned_mwh=energy
        )
        for i in hours
    )
    return mapping


def test_before_gate_returns_current_alone_and_sent_mail_never_affects_selection(
    morning: Morning,
) -> None:
    early = _publish(morning, READY, power=40)
    morning.sent(SLOT)
    _publish(morning, CHANGE, power=46)
    morning.at(CLOSE - EPS)
    before = page(morning, CLOSE - EPS)
    assert before["kgup_eligible"] is True
    assert before["reference"] is None
    gates = before["plan_deadlines"]
    assert gates is not None
    assert datetime.fromisoformat(gates["sale"]) == SLOT + 3 * HOUR + 30 * MINUTE
    assert datetime.fromisoformat(gates["plan"]) == CLOSE
    assert datetime.fromisoformat(gates["intraday_open"]) == INTRADAY_OPEN
    assert gates["revision_minutes"] == 30
    assert gates["intraday_minutes"] == 60

    # At exact G, kgup_forecast selects the latest pre-G live round (46),
    # never the mailed 09:00 round (40).
    lowered_version(early, SLOT + 2 * HOUR)
    after = page(morning, CLOSE)
    assert after["reference"] is not None
    assert after["reference"]["kind"] == "kgup_forecast"
    hours = reference(morning, CLOSE, "kgup_forecast", CHANGE)
    assert hours[9] == 46
    assert hours[10] == 46


def test_gate_plus_minus_one_microsecond_and_version_parity_with_livefc1(
    morning: Morning,
) -> None:
    early = _publish(morning, READY, power=40)
    # Revision of an older round cannot promote it ahead of a newer eligible round.
    lowered_version(early, CLOSE - 2 * EPS, 1)

    latest = _publish(morning, CLOSE - 5 * MINUTE, power=50)
    standing = lowered_version(latest, CLOSE - EPS, 1)
    lowered_version(latest, CLOSE, 2)
    lowered_version(latest, CLOSE + EPS, 3)

    # A round published at exact G is excluded; earlier standing round remains.
    _publish(morning, CLOSE - 2 * MINUTE, power=60, finished_at=CLOSE)

    data = page(morning, CLOSE + MINUTE)
    ref = data["reference"]
    assert ref is not None
    assert ref["kind"] == "kgup_forecast"
    assert datetime.fromisoformat(ref["at"]) == CLOSE - EPS
    by_hour = {
        datetime.fromisoformat(row["start"]).astimezone(TIMEZONE).hour: row["energy_mwh"]
        for row in ref["hours"]
    }
    assert by_hour[9] == 45

    shared = kgup_forecast_days(morning.facts.plant, TOMORROW, TOMORROW, CLOSE + MINUTE)[TOMORROW]
    assert shared.status == "live_on_time"
    assert shared.selected is not None
    assert shared.selected.forecast_id == latest.pk
    assert shared.selected.version_id == standing.pk
    assert shared.available_at == CLOSE - EPS
    assert shared.forecast[MIDNIGHT + 9 * HOUR] == 45


def test_retry_late_job_provisional_malformed_and_partial_kgup_leave_current_intact(
    morning: Morning,
) -> None:
    # Issue without publication evidence (retrying/failed job) -> no reference, current intact.
    unverified = morning.publish(READY, power=40)
    job = _slot(morning.facts.plant, unverified.reference_at)
    runtime._wait_until(job, CLOSE, error="retry")
    data = page(morning, CLOSE + MINUTE)
    assert data["result"]["intervals"][9]["energy_mwh"] == 40
    assert data["reference"] is None
    runtime._end(job, SlotStatus.FAILED, CLOSE + MINUTE)
    assert page(morning, CLOSE + 2 * MINUTE)["reference"] is None

    # Only late issue (published at exact G) -> no reference.
    _publish(morning, CLOSE, power=44, finished_at=CLOSE)
    late_page = page(morning, CLOSE + 3 * MINUTE)
    assert late_page["result"]["intervals"][9]["energy_mwh"] == 44
    assert late_page["reference"] is None

    # Partial pre-G forecast preserves valid hour 9 and keeps hour 10 as None.
    _publish(morning, READY + 10 * MINUTE, power=50, partial=True)
    hours = reference(morning, CLOSE + 4 * MINUTE, "kgup_forecast", READY + 10 * MINUTE)
    assert hours[9] == 50
    assert hours[10] is None

    # Provisional pre-G forecast suppresses comparison while keeping current intact.
    prov = _publish(morning, READY + 20 * MINUTE, power=48)
    stored_again(prov, diagnostics={"method": {"record_days": 2}})
    prov_page = page(morning, CLOSE + 5 * MINUTE)
    assert prov_page["result"]["intervals"][9]["energy_mwh"] == 44
    assert prov_page["reference"] is None

    # Malformed newer pre-G pick suppresses comparison without hiding current.
    broken = _publish(morning, READY + 30 * MINUTE, power=47)
    assert broken.payloads
    broken.payloads["60"]["intervals"] = "damaged"
    stored_again(broken)
    broken_page = page(morning, CLOSE + 6 * MINUTE)
    assert broken_page["result"]["intervals"][9]["energy_mwh"] == 44
    assert broken_page["reference"] is None


@pytest.mark.parametrize(("effect", "expected"), [("reduced_capacity", 30), ("grid_limit", 20)])
def test_stops_partial_losses_and_cancellation_around_gate(
    morning: Morning, effect: str, expected: int
) -> None:
    hours = tuple(
        WholeHour(50.0, (50.0,)) if i in (9, 10) else WholeHour(0.0, ()) for i in range(24)
    )
    whole = DayWithoutLosses(WholePlantDay(100.0, hours), (), 850.0)
    row = issue(morning.facts, TOMORROW, READY, 50, stages={WHOLE_PLANT: whole.as_dict()})
    _record_check(row, READY)

    # Full stop at 15:29 on hour 10, partial loss at 15:29 on hour 9.
    stop_before = morning.outage(
        CLOSE - MINUTE, since=MIDNIGHT + 10 * HOUR, until=MIDNIGHT + 11 * HOUR
    )
    morning.at(CLOSE - MINUTE)
    loss_before = save_incident(
        Member(morning.system.member),
        morning.system.tenant.pk,
        morning.system.region.pk,
        morning.facts.plant_id,
        kind="grid",
        title="Limit",
        notes="",
        effect=effect,
        starts_at=MIDNIGHT + 9 * HOUR,
        ends_at=MIDNIGHT + 10 * HOUR,
        stations_out=[],
        available_dc_mw=60 if effect == "reduced_capacity" else None,
        grid_limit_mw=20 if effect == "grid_limit" else None,
    )

    # Cancel both at 15:31.
    morning.cancel(stop_before, CLOSE + MINUTE)
    morning.cancel(loss_before, CLOSE + MINUTE)

    # Current reflects the cancellations (50 on both hours); KGÜP forecast stays frozen at 15:29.
    data = page(morning, CLOSE + 2 * MINUTE)
    assert data["result"]["intervals"][9]["energy_mwh"] == 50
    assert data["result"]["intervals"][10]["energy_mwh"] == 50
    kgup_hours = reference(morning, CLOSE + 2 * MINUTE, "kgup_forecast", READY)
    assert kgup_hours[9] == expected
    assert kgup_hours[10] == 0


def test_confirmation_precedence_withdrawal_midday_publication_and_past_override(
    morning: Morning,
) -> None:
    _publish(morning, READY, power=50)
    plant = morning.facts.plant
    actor = morning.system.member

    # Early confirmation recorded before G: hidden before G, preferred at G.
    morning.at(CLOSE - MINUTE)
    record_for(plant, actor, day=TOMORROW)
    assert page(morning, CLOSE - SECOND)["reference"] is None
    assert reference(morning, CLOSE, "confirmed", CLOSE - MINUTE)[9] == 1

    # Midday publication on D-1 (at 16:00, before D 00:00) is superseded
    # by confirmed until retracted.
    pub_at = CLOSE + 30 * MINUTE
    _official_plan(morning, pub_at, day=TOMORROW, energy=Decimal(7))
    assert reference(morning, pub_at + SECOND, "confirmed", CLOSE - MINUTE)[9] == 1

    # Retract confirmation -> published takes over immediately (before midnight!).
    morning.at(pub_at + 2 * SECOND)
    response = signed_in(actor).post(
        filed_url(plant) + "retract/",
        {"target_date": TOMORROW.isoformat(), "expected_revision": 1},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    assert reference(morning, pub_at + 3 * SECOND, "published", pub_at)[9] == 7

    # Re-confirming later supersedes published again.
    morning.at(MIDNIGHT + 5 * MINUTE)
    record_for(plant, actor, revision=2, day=TOMORROW)
    assert reference(morning, MIDNIGHT + 6 * MINUTE, "confirmed", MIDNIGHT + 5 * MINUTE)[9] == 3

    # On a past day, compatible active confirmation is still returned while plan_deadlines is None.
    past_page = page(morning, MIDNIGHT + 25 * HOUR, day=TOMORROW)
    assert past_page["plan_deadlines"] is None
    assert past_page["reference"] is not None
    assert past_page["reference"]["kind"] == "confirmed"


def test_gaps_no_overlap_never_admit_another_source_and_wrong_meter_or_basis(
    morning: Morning,
) -> None:
    _publish(morning, READY, power=50)
    plant = morning.facts.plant
    # Wrong basis on published -> ignored, kgup_forecast stands.
    mapping = _official_plan(
        morning,
        CLOSE + MINUTE,
        day=TOMORROW,
        basis=MeasurementBasis.AC_GENERATION,
        energy=Decimal(8),
    )
    assert reference(morning, CLOSE + 2 * MINUTE, "kgup_forecast", READY)[9] == 50

    # Wrong meter EIC on published -> ignored, kgup_forecast stands.
    morning.at(CLOSE + 3 * MINUTE)
    with transaction.atomic():
        EpiasConnection.objects.filter(plant=plant).update(eic="40W999999999999Z")
        record_knowledge(plant.pk)
    _official_plan(morning, CLOSE + 3 * MINUTE, day=TOMORROW, energy=Decimal(7), mapping=mapping)
    assert reference(morning, CLOSE + 4 * MINUTE, "kgup_forecast", READY)[9] == 50

    # Restore matching meter EIC, then publish ONLY hour 0 (zero overlap
    # with daylight 9-11): must never fall back to another source.
    morning.at(CLOSE + 5 * MINUTE)
    with transaction.atomic():
        EpiasConnection.objects.filter(plant=plant).update(eic=mapping.plant_eic)
        record_knowledge(plant.pk)
    _official_plan(
        morning,
        CLOSE + 5 * MINUTE,
        day=TOMORROW,
        energy=Decimal(0),
        hours=range(1),
        mapping=mapping,
    )
    assert page(morning, CLOSE + 6 * MINUTE)["reference"] is None

    # Compatible published with partial gap (hour 9 present, hour 10 missing):
    # gap stays None, never borrows kgup_forecast.
    _official_plan(
        morning,
        CLOSE + 7 * MINUTE,
        day=TOMORROW,
        energy=Decimal(7),
        hours=range(9, 10),
        mapping=mapping,
    )
    hours = reference(morning, CLOSE + 8 * MINUTE, "published", CLOSE + 7 * MINUTE)
    assert hours[9] == 7
    assert hours[10] is None


@pytest.mark.parametrize("now", [SLOT, CLOSE - HOUR])
def test_filing_deadlines_do_not_wait_for_the_forecast(morning: Morning, now: datetime) -> None:
    data = page(morning, now)
    assert data["result"] is None
    assert data["reference"] is None
    gates = data["plan_deadlines"]
    assert gates is not None
    assert datetime.fromisoformat(gates["sale"]) == SLOT + 3 * HOUR + 30 * MINUTE
    assert datetime.fromisoformat(gates["plan"]) == CLOSE
    assert datetime.fromisoformat(gates["intraday_open"]) == INTRADAY_OPEN


@pytest.mark.parametrize(
    ("grid_level", "seller"),
    [
        (GridLevel.DISTRIBUTION, SellerKind.INCUMBENT_SUPPLIER),
        (GridLevel.TRANSMISSION, SellerKind.INCUMBENT_SUPPLIER),
        (GridLevel.DISTRIBUTION, SellerKind.AGGREGATOR),
    ],
)
def test_unlicensed_days_exclude_kgup_even_for_transmission_and_aggregator(
    morning: Morning,
    monkeypatch: pytest.MonkeyPatch,
    grid_level: GridLevel,
    seller: SellerKind,
) -> None:
    small = mail_plant(monkeypatch, small=True, label=f"unlic-{grid_level}-{seller}")
    plant = small.facts.plant
    existing_regime = plant_regime(plant)
    next_rev = (existing_regime[0] + 1) if existing_regime is not None else 1
    first_day = existing_regime[1][0].first_day if existing_regime is not None else YESTERDAY
    record_regime(
        plant,
        (
            RegimeRow(
                entry=1,
                first_day=first_day,
                licence_kind=LicenceKind.UNLICENSED,
                grid_level=grid_level,
                seller=seller,
            ),
        ),
        actor=small.system.member,
        origin=RegimeOrigin.WORKSPACE,
        revision=next_rev,
        recorded_at=READY,
    )
    _publish(small, READY, power=0.04)

    # files_plan elsewhere stays intact for transmission/aggregator,
    # while Forecast excludes unlicensed.
    row = plant_regime(plant)
    assert row is not None
    active_row = row[1][-1]
    assert files_plan(TIMEZONE.key, active_row) is (
        grid_level == GridLevel.TRANSMISSION or seller == SellerKind.AGGREGATOR
    )

    for at, target in ((READY, TOMORROW), (CLOSE, TOMORROW), (MIDNIGHT + 25 * HOUR, TOMORROW)):
        data = page(small, at, day=target)
        assert data["kgup_eligible"] is False
        assert data["plan_deadlines"] is None
        assert data["reference"] is None

    # Unknown regime (no PlantRegime recorded) in Europe/Istanbul stays KGÜP-eligible.
    unknown_sys = make_system(label=f"unk-{grid_level}-{seller}")
    unknown_facts = enroll_reminder(unknown_sys, monkeypatch, name="Unknown Regime")
    unknown_site = Morning(unknown_sys, unknown_facts, small.schedule, monkeypatch)
    assert not PlantRegime.objects.filter(plant=unknown_facts.plant).exists()
    unknown_data = page(unknown_site, CLOSE, day=TOMORROW)
    assert unknown_data["kgup_eligible"] is True
    assert unknown_data["plan_deadlines"] is not None

    # Non-Istanbul timezone is not KGÜP-eligible.
    small.system.region.timezone = "Europe/Berlin"
    small.system.region.save(update_fields=("timezone",))
    PlantConfiguration.objects.filter(plant=plant).update(timezone="Europe/Berlin")
    berlin = page(small, CLOSE, day=TOMORROW)
    assert berlin["kgup_eligible"] is False
    assert berlin["plan_deadlines"] is None
    assert berlin["reference"] is None


def test_isolation_sibling_plant_two_firms_sharing_code_support_and_access_loss(
    morning: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    _publish(morning, READY, power=50)
    morning.at(CLOSE - MINUTE)
    record_for(morning.facts.plant, morning.system.member, day=TOMORROW)

    # Sibling plant in same firm (own region) sees its own forecast, never Plant 1's confirmation.
    morning.at(READY)
    sibling_region = submit_site(
        Member(morning.system.member),
        morning.system.tenant.pk,
        PlantParameters(production_start=date(2025, 10, 23), name="Sibling"),
        Values(100, 130, plant_today(), mounting_type="fixed"),
        latitude=40.1,
        longitude=32.1,
    )
    approve_region(morning.system.admin, sibling_region.pk, READY, verified_market_code=None)
    sibling_sys = replace(morning.system, region=sibling_region)
    sibling_plant = Plant.objects.get(region=sibling_region)
    sibling_facts = enroll(sibling_sys, sibling_plant, monkeypatch)
    sibling = Morning(sibling_sys, sibling_facts, morning.schedule, monkeypatch)
    _publish(sibling, READY, power=30)
    assert reference(sibling, CLOSE, "kgup_forecast", READY)[9] == 30

    # Second authenticated firm sharing the same EIC code cannot see Firm 1's
    # confirmation or forecast endpoint.
    firm2 = mail_plant(monkeypatch, label="firm2")
    firm2_sys = firm2.system
    eic = "40W000000000123A"
    PlantConfiguration.objects.filter(plant=morning.facts.plant).update(eic=eic)
    PlantConfiguration.objects.filter(plant=firm2.facts.plant).update(eic=eic)
    _publish(firm2, READY, power=25)
    assert reference(firm2, CLOSE, "kgup_forecast", READY)[9] == 25

    cross = signed_in(firm2_sys.member).get(
        filed_url(morning.facts.plant).replace("filed-plan/", "forecast/"),
        {"date": TOMORROW.isoformat()},
    )
    assert cross.status_code in (403, 404)

    # Support visit can read forecast & reference; closing the visit or losing
    # membership returns 403.
    morning.at(CLOSE)
    support_client, visit = operator_in_visit(morning.system.tenant)
    headers = support_headers(support_client, visit)
    forecast_url = filed_url(morning.facts.plant).replace("filed-plan/", "forecast/")
    support_resp = support_client.get(forecast_url, {"date": TOMORROW.isoformat()}, headers=headers)
    assert support_resp.status_code == 200, support_resp.content
    support_data = cast(dict[str, Any], support_resp.json())
    assert support_data["reference"] is not None
    assert support_data["reference"]["kind"] == "confirmed"
    SupportVisit.objects.filter(pk=visit.pk).update(closed_at=CLOSE + SECOND, closing="left")
    morning.at(CLOSE + 2 * SECOND)
    revoked_support = support_client.get(
        forecast_url, {"date": TOMORROW.isoformat()}, headers=headers
    )
    assert revoked_support.status_code == 403

    viewer_user = firm2_sys.member
    membership = Membership.objects.create(
        user=viewer_user, tenant=morning.system.tenant, role=WorkspaceRole.VIEWER
    )
    assert page(morning, CLOSE + 2 * SECOND, actor=viewer_user)["reference"]["kind"] == "confirmed"
    membership.delete()
    revoked_member = signed_in(viewer_user).get(
        filed_url(morning.facts.plant).replace("filed-plan/", "forecast/"),
        {"date": TOMORROW.isoformat()},
    )
    assert revoked_member.status_code == 403


def test_quarters_and_hours_compare_the_same_local_hours_and_readings_failure(
    morning: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    _publish(morning, READY, hours=(4, 5), quarters=True)
    _publish(morning, CLOSE + MINUTE, hours=(5, 4), quarters=True)

    hourly = page(morning, CLOSE + 2 * MINUTE, 60)
    quarters = page(morning, CLOSE + 2 * MINUTE, 15)
    assert quarters["result"]["resolution_minutes"] == 15
    assert hourly["reference"]["kind"] == "kgup_forecast"
    assert [row["delta_mwh"] for row in hourly["reference"]["hours"] if row["delta_mwh"]] == [1, -1]
    assert quarters["reference"] == hourly["reference"]

    # Today's readings failure leaves forecast and reference usable.
    from pyracast.method_forecasts import outlook_readings as mod

    def fail_readings(*_args: Any, **_kwargs: Any) -> Any:
        raise OperationalError("readings timeout")

    monkeypatch.setattr(mod, "native_production_days", fail_readings)
    today_issue = issue(morning.facts, TODAY, READY - 24 * HOUR, 40)
    _record_check(today_issue, READY - 24 * HOUR)
    today_data = page(morning, SLOT + 3 * HOUR, day=TODAY)
    assert today_data["readings_unavailable"] is True
    assert today_data["actual_hours"] == []
    assert today_data["result"] is not None
    assert today_data["reference"] is not None
    assert today_data["reference"]["kind"] == "kgup_forecast"


def test_write_spanning_gate_with_two_connections_shows_commit_clock_limitation(
    morning: Morning,
) -> None:
    """Two-connection test proving a transaction opened before G with committed_at < G is invisible
    to a reader at G until it commits after G, after which recorded timestamps include it."""
    base = _publish(morning, READY, power=50)
    inserted, release = Event(), Event()

    def write_spanning_gate() -> None:
        try:
            with transaction.atomic():
                lowered_version(base, CLOSE - EPS, 1)
                inserted.set()
                assert release.wait(timeout=10)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        writer: Future[None] = pool.submit(write_spanning_gate)
        try:
            assert inserted.wait(timeout=10)
            # While the transaction spanning G is uncommitted, the Forecast API at G sees base (50).
            during = reference(morning, CLOSE, "kgup_forecast", READY)
            assert during[9] == 50
        finally:
            release.set()
        writer.result(timeout=10)

    # Once committed after G with committed_at = G - 1 us, recorded timestamps admit version 1 (45).
    after = reference(morning, CLOSE + SECOND, "kgup_forecast", CLOSE - EPS)
    assert after[9] == 45


def test_today_actual_hours_returns_finished_complete_readings_and_flags_provisional(
    morning: Morning,
) -> None:
    """Today's forecast returns finished complete actual hours (excluding ongoing/future hours),
    flags provisional realtime readings, and suppresses false-zero spans."""
    plant = morning.facts.plant
    configuration = plant.current_configuration
    assert configuration is not None
    conn = production_provider(morning.system, plant)
    now_at = datetime.combine(TODAY, time(11, 30), tzinfo=TIMEZONE)
    values: list[str | None] = [None] * 24
    values[9] = "5.5"
    values[10] = "0"
    values[11] = "9.9"  # ongoing hour 11:00-12:00 must be excluded
    meter_acquisition(
        (configuration, conn),
        kind="realtime_generation",
        day=TODAY,
        values=values,
        collected_at=now_at - MINUTE,
        available_at=now_at - MINUTE,
    )
    # Mark 10:00-11:00 as a false-zero rejected stop candidate so it is excluded from actual_hours.
    ten = datetime.combine(TODAY, time(10, 0), tzinfo=TIMEZONE)
    eleven = datetime.combine(TODAY, time(11, 0), tzinfo=TIMEZONE)
    card = OutageCandidate.objects.create(
        plant=plant,
        kind=OutageCandidateKind.FULL_STOP,
        status="recovered",
        priority="red",
        starts_at=ten,
        ends_at=eleven,
        observed_through=eleven,
        actual_mwh=0,
        expected_mwh=25,
        severity=1,
        evidence={},
        evidence_start=ten,
        evidence_end=eleven,
        evaluated_at=now_at - 2 * MINUTE,
        algorithm_version="stops-1",
        tracked_from=ten,
        tracked_through=eleven,
        review_status=OutageReviewStatus.REJECTED,
        reviewed_at=now_at - MINUTE,
        reviewed_by=morning.system.member,
    )
    StopDecision.objects.create(
        plant=plant,
        starts_at=ten,
        ends_at=eleven,
        still_standing=False,
        verdict="asked",
        evidence={"proven": [ten.isoformat()]},
        engine_version="stops-1",
        candidate=card,
        decided_at=now_at - 2 * MINUTE,
    )
    today_issue = issue(morning.facts, TODAY, READY - 24 * HOUR, 40)
    _record_check(today_issue, READY - 24 * HOUR)

    data = page(morning, now_at, day=TODAY)
    assert data["readings_unavailable"] is False
    by_hour = {
        datetime.fromisoformat(row["start"]).astimezone(TIMEZONE).hour: row
        for row in data["actual_hours"]
    }
    assert sorted(by_hour) == [9]
    assert by_hour[9]["energy_mwh"] == pytest.approx(5.5)
    assert by_hour[9]["provisional"] is True

    # Tomorrow must not return actual_hours.
    tomorrow_data = page(morning, now_at, day=TOMORROW)
    assert tomorrow_data["actual_hours"] == []


def test_damaged_reference_records_drop_only_the_reference(
    morning: Morning, caplog: pytest.LogCaptureFixture
) -> None:
    _publish(morning, READY, power=44)
    stop = morning.outage(CLOSE - MINUTE, since=MIDNIGHT + 10 * HOUR, until=MIDNIGHT + 11 * HOUR)
    morning.cancel(stop, CLOSE + MINUTE)
    assert reference(morning, CLOSE + 2 * MINUTE, "kgup_forecast", READY)[10] == 0

    def only_the_forecast_is_left(record: str) -> None:
        caplog.clear()
        with caplog.at_level("WARNING", logger="pyracast.stored_data"):
            data = page(morning, CLOSE + 2 * MINUTE)
        assert data["result"]["intervals"][10]["energy_mwh"] == 44
        assert data["plan_deadlines"] is not None
        assert data["reference"] is None
        (fault,) = [row.getMessage() for row in caplog.records]
        assert "step=forecast_reference" in fault
        assert f"record={record}:" in fault

    before = IncidentRevision.objects.get(incident=stop, revision=1)
    whole = dict(before.snapshot)
    IncidentRevision.objects.filter(pk=before.pk).update(
        snapshot={key: value for key, value in whole.items() if key != "stations_out"}
    )
    only_the_forecast_is_left("incident_revision")

    IncidentRevision.objects.filter(pk=before.pk).update(snapshot=whole)
    MethodCheck.objects.create(
        job=MethodSlotJob.objects.get(methodcheck__isnull=False),
        check_at=READY + MINUTE,
        started_at=READY + MINUTE,
        finished_at=READY + MINUTE,
        runs=[],
        issued=[{"day": TOMORROW.isoformat(), "label": ["damaged"]}],
        late_days=[],
        meter_day_complete=True,
    )
    only_the_forecast_is_left("method_check")


def test_the_answer_names_its_own_moment_beside_the_cutoff_of_a_past_forecast(
    morning: Morning,
) -> None:
    row = _publish(morning, READY, power=40)
    read_at = MIDNIGHT + 34 * HOUR
    past = page(morning, read_at)
    assert past["freshness"] == "archived"
    assert datetime.fromisoformat(past["as_of"]) == row.cutoff_at
    assert datetime.fromisoformat(past["answered_at"]) == read_at
    coming = page(morning, READY + MINUTE)
    assert datetime.fromisoformat(coming["answered_at"]) == READY + MINUTE
