from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.db import OperationalError, connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.accounts.authorization import Platform
from pyracast.accounts.models import SupportVisit, Tenant
from pyracast.errors import DomainError, ErrorCode, ForbiddenError
from pyracast.incidents.candidates import RejectCandidate, review_candidate
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import OfficialScheduleMapping
from pyracast.method_forecasts.models import MethodCheck, MethodSlotJob, SlotPhase, SlotStatus
from pyracast.outreach.models import LastMailDay, LastMailDayEnd
from pyracast.plants.capacity import Row, plant_capacity, record_capacity
from pyracast.plants.comparison_figure import issued_hourly_forecast
from pyracast.plants.models import (
    CapacityOrigin,
    IssueVersionReason,
    MeasurementBasis,
    MethodIssue,
    MethodIssueVersion,
    ObservationQuality,
    PlantCapacity,
    ProductionObservation,
)
from pyracast.plants.plan_source import OfficialPlanHour
from pyracast.platform_admin.trial_adoption import trial_adoption
from pyracast.regions.models import Region
from tests.support.domain import NOW
from tests.support.incidents import incident
from tests.support.meter_periods import meter_source
from tests.support.provisional_measurements import acquisition
from tests.support.series_reads import (
    SeriesReads,
    local_day,
    official_day,
    official_mapping,
    plan_day_start,
)
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.stop_questions import asked_stop
from tests.support.updated_forecast_mail import on_record_days

pytestmark = pytest.mark.django_db(transaction=True)

MARKET = ZoneInfo("Europe/Istanbul")
HOUR = timedelta(hours=1)


def _local(offset: int, clock: time) -> datetime:
    return datetime.combine(local_day(offset), clock, MARKET)


def _platform_admin(username: str = "adoption-op") -> User:
    return User.objects.create_superuser(
        username=username, email=f"{username}@example.test", password=None
    )


def _open_trial(
    read: SeriesReads,
    operator: User,
    *,
    started_at: datetime,
    end_day: date | None = None,
) -> LastMailDay:
    return LastMailDay.objects.create(
        plant=read.plant,
        day=end_day or (local_day(0) + timedelta(days=25)),
        trial=True,
        set_by=operator,
        set_at=started_at,
    )


def _morning_issue(read: SeriesReads, offset: int, **kwargs: Any) -> MethodIssue:
    moment = _local(offset - 1, time(8, 50))
    return read.issue(
        offset,
        issued_at=kwargs.pop("issued_at", moment),
        slot_at=kwargs.pop("slot_at", moment),
        **kwargs,
    )


def _hourly_plan_from_issue(
    issue: MethodIssue, *, delta: Decimal = Decimal(0)
) -> dict[int, Decimal]:
    loaded = MethodIssue.objects.get(pk=issue.pk)
    figure = issued_hourly_forecast(loaded, context="test_trial_adoption")
    by_local_hour: dict[int, Decimal] = {}
    for (start, _end), value in figure.items():
        local_hour = start.astimezone(MARKET).hour
        adjusted = max(Decimal(0), Decimal(repr(value)) + delta)
        by_local_hour[local_hour] = adjusted.quantize(Decimal("0.01"))
    return by_local_hour


def _add_version(
    issue: MethodIssue,
    *,
    version_number: int,
    committed_at: datetime,
    scale: float,
    record_days: int = 30,
    damaged: bool = False,
) -> MethodIssueVersion:
    payloads: dict[str, Any] = {}
    assert issue.payloads is not None
    for key, payload in issue.payloads.items():
        scaled_intervals = []
        for interval in payload["intervals"]:
            updated = dict(interval)
            if updated.get("energy_mwh") is not None:
                updated["energy_mwh"] = round(float(updated["energy_mwh"]) * scale, 4)
            scaled_intervals.append(updated)
        scaled_payload = dict(payload)
        scaled_payload["intervals"] = [] if damaged else scaled_intervals
        if (
            "daylight" in scaled_payload
            and scaled_payload["daylight"].get("energy_mwh") is not None
        ):
            scaled_payload["daylight"] = {
                **scaled_payload["daylight"],
                "energy_mwh": round(float(scaled_payload["daylight"]["energy_mwh"]) * scale, 4),
            }
        payloads[key] = scaled_payload
    return MethodIssueVersion.objects.create(
        issue=issue,
        plant=issue.plant,
        capacity=issue.capacity,
        version_number=version_number,
        call_fingerprint=f"{version_number:064x}",
        day_fingerprint=f"{version_number + 100:064x}",
        incident_revision_ids=[],
        reason=IssueVersionReason.OUTAGE_RECORD,
        calculated_at=committed_at,
        committed_at=committed_at,
        payloads=payloads,
        steps=issue.steps,
        inputs=issue.inputs,
        diagnostics={"method": {"record_days": record_days}},
    )


def test_early_trial_day4_uses_provisional_and_unmetered_and_settlement_never_double_counts(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    operator = _platform_admin()
    _open_trial(read, operator, started_at=_local(-5, time(8, 0)))
    config = read.plant.current_configuration
    assert config is not None
    source = (config, meter_source(read.plant, read.system.member))
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)

    for offset in (-3, -2, -1):
        issue = _morning_issue(read, offset)
        official_day(
            read,
            mapping,
            offset,
            energy=_hourly_plan_from_issue(issue, delta=Decimal("3.50")),
        )
    # Day -3 has provisional only; Day -2 has settlement + provisional; Day -1 is unmetered.
    acquisition(source, day=local_day(-3), values=["20"] * 24)
    acquisition(source, day=local_day(-2), values=["20"] * 24)
    acquisition(source, "settlement_injection", day=local_day(-2), values=["19"] * 24)

    with CaptureQueriesContext(connection) as queries:
        report = trial_adoption(Platform(operator), read.system.tenant.pk, read.plant.pk, now=NOW)

    assert len(queries) <= 35
    w7 = report.windows["7"]
    assert w7.eligible_days == 3
    assert w7.classification == "independent"
    assert w7.independent_baseline_usable is True
    assert w7.meter_hours.settlement > 0
    assert w7.meter_hours.provisional > 0
    assert w7.meter_hours.unmetered > 0
    assert (
        w7.meter_hours.settlement + w7.meter_hours.provisional + w7.meter_hours.unmetered
        == w7.paired_hours
    )

    payload = report.as_dict()
    assert payload["plan_source"] == "epias_first_kgup"
    assert payload["forecast_decision"] == "09:00"
    assert payload["engagement"] == {
        "tracking": "not_recorded",
        "forecast_view_days": None,
        "forecast_export_days": None,
    }


def test_morning_exact_copy_and_other_prefiling_version_copy_trigger_contamination(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    operator = _platform_admin()
    _open_trial(read, operator, started_at=_local(-8, time(8, 0)))
    meter_source(read.plant, read.system.member)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)

    # Day -3: KGÜP exactly matches 09:00 morning forecast.
    issue_3 = _morning_issue(read, -3)
    official_day(read, mapping, -3, energy=_hourly_plan_from_issue(issue_3))

    # Day -2: 09:00 morning forecast has a pre-09:00 version AND a 12:15 pre-filing version.
    # Desk copies the 12:15 version -> exact_other_prefiling_match!
    issue_2 = _morning_issue(read, -2)
    _add_version(issue_2, version_number=1, committed_at=_local(-3, time(8, 55)), scale=0.95)
    ver_1215 = _add_version(
        issue_2, version_number=2, committed_at=_local(-3, time(12, 15)), scale=0.70
    )
    # Also add a post-15:30 version that must be ignored for pre-filing match.
    _add_version(issue_2, version_number=3, committed_at=_local(-3, time(15, 30)), scale=0.50)
    # Build plan matching ver_1215 exactly.
    plan_1215 = {
        datetime.fromisoformat(iv["start"]).astimezone(MARKET).hour: Decimal(
            repr(iv["energy_mwh"])
        ).quantize(Decimal("0.01"))
        for iv in ver_1215.payloads["60"]["intervals"]
    }
    official_day(read, mapping, -2, energy=plan_1215)

    # Day -1: Desk matches ONLY the exact 15:30:00 version -> must NOT count as pre-filing copy.
    # Also attach D-2 issue, post-15:30 issue, provisional version, damaged version, provisional
    # base issue, and damaged base issue to verify all prefiling candidate filters.
    issue_1 = _morning_issue(read, -1)
    ver_at_deadline = _add_version(
        issue_1, version_number=1, committed_at=_local(-2, time(15, 30)), scale=0.60
    )
    _add_version(
        issue_1, version_number=2, committed_at=_local(-2, time(11, 0)), scale=0.80, record_days=13
    )
    _add_version(
        issue_1, version_number=3, committed_at=_local(-2, time(11, 30)), scale=0.80, damaged=True
    )
    read.issue(-1, issued_at=_local(-3, time(8, 40)), slot_at=_local(-3, time(8, 40)))
    read.issue(-2, issued_at=_local(-3, time(16, 0)), slot_at=_local(-3, time(16, 0)))
    prov_other = read.issue(-1, issued_at=_local(-2, time(12, 0)), slot_at=_local(-2, time(12, 0)))
    on_record_days(prov_other, 13)
    read.issue(-1, issued_at=_local(-2, time(13, 0)), slot_at=_local(-2, time(13, 0)), damage=True)
    plan_at_deadline = {
        datetime.fromisoformat(iv["start"]).astimezone(MARKET).hour: Decimal(
            repr(iv["energy_mwh"])
        ).quantize(Decimal("0.01"))
        for iv in ver_at_deadline.payloads["60"]["intervals"]
    }
    official_day(read, mapping, -1, energy=plan_at_deadline)

    report = trial_adoption(Platform(operator), read.system.tenant.pk, read.plant.pk, now=NOW)
    w7 = report.windows["7"]
    assert w7.exact_morning_match_days == 1
    assert w7.exact_other_prefiling_match_days == 1
    assert w7.classification == "contaminated"
    assert w7.possible_contamination is True
    assert w7.independent_baseline_usable is False


def test_invalid_daylight_figure_never_triggers_exact_match_regression(
    series_reads: SeriesReads,
) -> None:
    # Regression for C2: an issue with daylight.complete=False (figure.reason != None) must be
    # excluded as invalid_forecast even when most daylight intervals are present and match KGUP.
    read = series_reads
    operator = _platform_admin()
    _open_trial(read, operator, started_at=_local(-5, time(8, 0)))
    meter_source(read.plant, read.system.member)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)

    issue = _morning_issue(read, -1, partial=True)
    # Build plan matching the stored intervals verbatim.
    assert issue.payloads is not None
    plan = {
        datetime.fromisoformat(iv["start"]).astimezone(MARKET).hour: Decimal(
            repr(iv["energy_mwh"])
        ).quantize(Decimal("0.01"))
        for iv in issue.payloads["60"]["intervals"]
        if iv.get("energy_mwh") is not None
    }
    official_day(read, mapping, -1, energy=plan)

    report = trial_adoption(Platform(operator), read.system.tenant.pk, read.plant.pk, now=NOW)
    w7 = report.windows["7"]
    assert w7.eligible_days == 0
    assert w7.exact_morning_match_days == 0
    assert w7.excluded_days["invalid_forecast"] == 1


def test_morning_cutoff_visibility_provisional_recalculated_and_invalid_exclusions(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    operator = _platform_admin()
    _open_trial(read, operator, started_at=_local(-10, time(8, 0)))
    meter_source(read.plant, read.system.member)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)

    # Day -6: exact 09:00:00 accepted.
    i6 = _morning_issue(read, -6, issued_at=_local(-7, time(9, 0)), slot_at=_local(-7, time(8, 40)))
    official_day(read, mapping, -6, energy=_hourly_plan_from_issue(i6, delta=Decimal("2")))

    # Day -5: 09:00:00.000001 rejected -> no_live_forecast.
    late = _local(-6, time(9, 0)) + timedelta(microseconds=1)
    _morning_issue(read, -5, issued_at=late, slot_at=_local(-6, time(8, 40)))
    official_day(read, mapping, -5, energy=dict.fromkeys(range(24), 10))

    # Day -4: issued at 08:50, but MethodCheck finished at 09:01 -> shown_at > 09:00 -> rejected.
    slot_4 = _local(-5, time(8, 40))
    issue_4 = _morning_issue(read, -4, issued_at=_local(-5, time(8, 50)), slot_at=slot_4)
    job_4 = MethodSlotJob.objects.create(
        plant=read.plant,
        slot_at=slot_4,
        phase=SlotPhase.WINDOW,
        status=SlotStatus.SUCCEEDED,
        available_at=slot_4,
        finished_at=_local(-5, time(9, 1)),
    )
    MethodCheck.objects.create(
        job=job_4,
        check_at=_local(-5, time(8, 50)),
        started_at=_local(-5, time(8, 50)),
        finished_at=_local(-5, time(9, 1)),
        runs=[],
        issued=[
            {
                "label": issue_4.slot_at.astimezone(UTC).isoformat(),
                "day": local_day(-4).isoformat(),
            }
        ],
        late_days=[],
        meter_day_complete=True,
    )
    official_day(read, mapping, -4, energy=dict.fromkeys(range(24), 10))

    # Day -3: retrospective only -> recalculated.
    read.retrospective(-3, time(8, 50))
    official_day(read, mapping, -3, energy=dict.fromkeys(range(24), 10))

    # Day -2: provisional forecast (13 record days) -> provisional_forecast.
    i2 = _morning_issue(read, -2)
    on_record_days(i2, 13)
    official_day(read, mapping, -2, energy=dict.fromkeys(range(24), 10))

    # Day -1: damaged/invalid forecast -> invalid_forecast.
    _morning_issue(read, -1, damage=True)
    official_day(read, mapping, -1, energy=dict.fromkeys(range(24), 10))

    report = trial_adoption(Platform(operator), read.system.tenant.pk, read.plant.pk, now=NOW)
    w7 = report.windows["7"]
    assert w7.eligible_days == 1
    assert w7.excluded_days["no_live_forecast"] == 2
    assert w7.excluded_days["recalculated"] == 1
    assert w7.excluded_days["provisional_forecast"] == 1
    assert w7.excluded_days["invalid_forecast"] == 1
    assert w7.classification == "insufficient_data"


def test_incompatible_plan_basis_is_excluded(series_reads: SeriesReads) -> None:
    read = series_reads
    operator = _platform_admin()
    _open_trial(read, operator, started_at=_local(-10, time(8, 0)))
    meter_source(read.plant, read.system.member)
    bad_mapping = official_mapping(read, MeasurementBasis.AC_GENERATION)
    i4 = _morning_issue(read, -4)
    official_day(read, bad_mapping, -4, energy=_hourly_plan_from_issue(i4))
    report_bad = trial_adoption(Platform(operator), read.system.tenant.pk, read.plant.pk, now=NOW)
    assert report_bad.windows["7"].excluded_days["incompatible_plan"] == 1


def test_outage_curtailment_false_zero_and_plan_errors_are_excluded(
    series_reads: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read = series_reads
    operator = _platform_admin()
    _open_trial(read, operator, started_at=_local(-10, time(8, 0)))
    # Day -2: real meter readings (0 MWh on hour 11 so rejected stop produces a true false-zero
    # exclusion), plus a curtailed quarter on hour 10 and missing plan hour 12!
    config = read.plant.current_configuration
    assert config is not None
    source = (config, meter_source(read.plant, read.system.member))
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)

    # Day -3: unplanned full stop covering whole day excludes all hours -> low_hour_coverage.
    i3 = _morning_issue(read, -3)
    official_day(read, mapping, -3, energy=_hourly_plan_from_issue(i3, delta=Decimal("2")))
    d3_start, d3_end = local_day_bounds(local_day(-3), MARKET.key)
    incident(read.system, read.plant, d3_start, d3_end)

    # Day -2: curtailed quarter on hour 10 + false-zero on hour 11 + missing energy on hour 12.
    i2 = _morning_issue(read, -2, missing_hour_energy=12)
    full_plan_d2 = _hourly_plan_from_issue(i2, delta=Decimal("2"))
    official_day(read, mapping, -2, energy=full_plan_d2)
    d2_values: list[str | None] = ["20"] * 24
    d2_values[11] = "0"
    acquisition(source, day=local_day(-2), values=d2_values)
    d2_start = plan_day_start(read, -2)
    ProductionObservation.objects.create(
        plant=read.plant,
        configuration=config,
        measurement_basis=MeasurementBasis.NET_EXPORT,
        starts_at=d2_start + 10 * HOUR,
        ends_at=d2_start + 10 * HOUR + timedelta(minutes=15),
        energy_mwh=Decimal("1.0"),
        quality=ObservationQuality.CURTAILED,
        source="manual",
        recorded_by=read.system.member,
    )
    card = asked_stop(read.plant, d2_start + 11 * HOUR, d2_start + 12 * HOUR)
    review_candidate(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        candidate_id=card.pk,
        expected_revision=card.revision,
        decision=RejectCandidate(""),
    )

    # Verify DC capacity fallback via a new capacity revision without AC/export bounds.
    rev, existing_rows = plant_capacity(read.plant)
    record_capacity(
        read.plant,
        [replace(existing_rows[0], export_limit_mw=None, inverter_capacity_mw=None)],
        actor=operator,
        origin=CapacityOrigin.PLATFORM,
        revision=rev + 1,
        recorded_at=NOW - HOUR,
    )

    from pyracast.method_forecasts.as_issued_reads import daylight_hours

    expected_d2_daylight = len(daylight_hours(local_day(-2), config))
    report = trial_adoption(Platform(operator), read.system.tenant.pk, read.plant.pk, now=NOW)
    assert report.windows["7"].excluded_days["low_hour_coverage"] == 1
    assert report.windows["7"].capacity_fallback_days == 1
    # Exactly 3 daylight hours excluded on Day -2: hour 10 (curtailed), 11 (false zero), 12.
    assert report.windows["7"].paired_hours == expected_d2_daylight - 3

    # Ambiguous plan (duplicate interval_start) -> excluded as ambiguous_plan.
    dup_start = plan_day_start(read, -1) + 10 * HOUR
    dup_hour = OfficialPlanHour(
        interval_start=dup_start,
        interval_end=dup_start + HOUR,
        planned_mwh=Decimal("10"),
        retrieved_at=NOW - HOUR,
        measurement_basis=MeasurementBasis.NET_EXPORT,
        snapshot_id=1,
        mapping_id=mapping.pk,
        matches_meter=True,
    )
    monkeypatch.setattr(
        "pyracast.platform_admin.trial_adoption.official_schedule_hours",
        lambda *_a, **_kw: [dup_hour, dup_hour],
    )
    report_dup = trial_adoption(Platform(operator), read.system.tenant.pk, read.plant.pk, now=NOW)
    assert report_dup.windows["7"].excluded_days["ambiguous_plan"] == 1


def test_trial_started_at_chain_and_st1_non_trial_and_auth_guards(
    series_reads: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read = series_reads
    operator = _platform_admin()
    plain = User.objects.create_user(username="plain-adoption", email="pa@example.test")

    # Auth refusals.
    with pytest.raises(ForbiddenError) as err_plain:
        trial_adoption(Platform(plain), read.system.tenant.pk, read.plant.pk, now=NOW)
    assert err_plain.value.code == ErrorCode.PLATFORM_ADMIN_REQUIRED

    # Non-trial plant -> 404.
    with pytest.raises(DomainError) as err_notrial:
        trial_adoption(Platform(operator), read.system.tenant.pk, read.plant.pk, now=NOW)
    assert err_notrial.value.status == 404

    # Withdrawn old trial + moved current trial chain: only moved chain counts!
    t0 = _local(-20, time(8, 0))
    t1 = _local(-15, time(8, 0))
    t2 = _local(-6, time(8, 0))
    t3 = _local(-3, time(8, 0))
    LastMailDay.objects.create(
        plant=read.plant,
        day=local_day(-1),
        trial=True,
        set_by=operator,
        set_at=t0,
        closed_as=LastMailDayEnd.WITHDRAWN,
        closed_at=t1,
    )
    LastMailDay.objects.create(
        plant=read.plant,
        day=local_day(10),
        trial=True,
        set_by=operator,
        set_at=t2,
        closed_as=LastMailDayEnd.MOVED,
        closed_at=t3,
    )
    LastMailDay.objects.create(
        plant=read.plant,
        day=local_day(24),
        trial=True,
        set_by=operator,
        set_at=t3,
    )

    report = trial_adoption(Platform(operator), read.system.tenant.pk, read.plant.pk, now=NOW)
    assert report.trial_started_at == t2
    # Days before t2 are excluded as before_trial in the 14-day window.
    assert report.windows["14"].excluded_days["before_trial"] > 0

    # Active support visit blocks platform admin.
    now = timezone.now()
    visit = SupportVisit.objects.create(
        user=operator,
        tenant_id=read.system.tenant.pk,
        workspace=read.system.tenant.name,
        reason="Review",
        session_digest="c" * 64,
        started_at=now,
        ends_at=now + timedelta(minutes=20),
    )
    with pytest.raises(ForbiddenError) as err_sup:
        trial_adoption(Platform(operator), read.system.tenant.pk, read.plant.pk, now=NOW)
    assert err_sup.value.code == ErrorCode.SUPPORT_READ_ONLY
    SupportVisit.objects.filter(pk=visit.pk).update(closed_at=now, closing="left")

    # Wrong tenant -> 404.
    with pytest.raises(DomainError) as err_wrong_tenant:
        trial_adoption(Platform(operator), read.system.tenant.pk + 999, read.plant.pk, now=NOW)
    assert err_wrong_tenant.value.status == 404

    # Internal ST1 tenant -> 404.
    Tenant.objects.filter(pk=read.system.tenant.pk).update(is_internal=True)
    with pytest.raises(DomainError) as err_st1:
        trial_adoption(Platform(operator), read.system.tenant.pk, read.plant.pk, now=NOW)
    assert err_st1.value.status == 404
    Tenant.objects.filter(pk=read.system.tenant.pk).update(is_internal=False)

    # Stopped delivery -> 404.
    Region.objects.filter(pk=read.system.region.pk).update(delivery_ends_at=NOW)
    with pytest.raises(DomainError) as err_stopped:
        trial_adoption(Platform(operator), read.system.tenant.pk, read.plant.pk, now=NOW)
    assert err_stopped.value.status == 404
    Region.objects.filter(pk=read.system.region.pk).update(delivery_ends_at=None)

    # OperationalError maps to 503.
    monkeypatch.setattr(
        "pyracast.platform_admin.trial_adoption.plant_capacity",
        lambda *_a, **_kw: (_ for _ in ()).throw(OperationalError("timeout")),
    )
    with pytest.raises(DomainError) as err_503:
        trial_adoption(Platform(operator), read.system.tenant.pk, read.plant.pk, now=NOW)
    assert err_503.value.status == 503

    # Also verify _day_capacity handles inverter AC bound, missing, and non-positive rows cleanly.
    from pyracast.platform_admin.trial_adoption import _day_capacity

    assert _day_capacity((), local_day(-1), MeasurementBasis.NET_EXPORT) == (None, False)
    zero_row = Row(1, local_day(-30), None, 0.0)
    assert _day_capacity((zero_row,), local_day(-1), MeasurementBasis.NET_EXPORT) == (None, False)
    ac_row = Row(1, local_day(-30), 60.0, 80.0, inverter_capacity_mw=50.0)
    assert _day_capacity((ac_row,), local_day(-1), MeasurementBasis.NET_EXPORT) == (
        Decimal("50.0"),
        False,
    )
    assert PlantCapacity.objects.filter(plant=read.plant).exists()
    assert OfficialScheduleMapping.objects.filter(plant=read.plant).count() == 0


@pytest.mark.parametrize(
    "closing",
    [
        LastMailDayEnd.WITHDRAWN,
        LastMailDayEnd.ACCEPTED,
        LastMailDayEnd.STOPPED,
        LastMailDayEnd.RESTORED,
    ],
)
def test_trial_chain_stops_at_equal_timestamp_closed_boundary(
    series_reads: SeriesReads,
    closing: LastMailDayEnd,
) -> None:
    # Regression for M2: equal-timestamp closed row between an older MOVED row and the open row
    # must stop the chain immediately.
    read = series_reads
    operator = _platform_admin(f"chain-op-{closing}")
    t_old = _local(-10, time(8, 0))
    t_boundary = _local(-3, time(8, 0))

    LastMailDay.objects.create(
        plant=read.plant,
        day=local_day(5),
        trial=True,
        set_by=operator,
        set_at=t_old,
        closed_as=LastMailDayEnd.MOVED,
        closed_at=t_boundary,
    )
    LastMailDay.objects.create(
        plant=read.plant,
        day=local_day(10),
        trial=True,
        set_by=operator,
        set_at=t_boundary,
        closed_as=closing,
        closed_at=t_boundary,
    )
    LastMailDay.objects.create(
        plant=read.plant,
        day=local_day(25),
        trial=True,
        set_by=operator,
        set_at=t_boundary,
    )

    report = trial_adoption(Platform(operator), read.system.tenant.pk, read.plant.pk, now=NOW)
    assert report.trial_started_at == t_boundary


def test_30_day_multi_version_query_budget_stays_constant(series_reads: SeriesReads) -> None:
    # Regression for L2: 30 full days with multiple versions must stay well within <= 35 queries.
    read = series_reads
    operator = _platform_admin("budget-op")
    _open_trial(read, operator, started_at=_local(-35, time(8, 0)))
    meter_source(read.plant, read.system.member)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT, first_offset=-35)

    for offset in range(-30, 0):
        issue = _morning_issue(read, offset)
        _add_version(
            issue, version_number=1, committed_at=_local(offset - 1, time(11, 0)), scale=0.95
        )
        official_day(
            read,
            mapping,
            offset,
            energy=_hourly_plan_from_issue(issue, delta=Decimal("3.00")),
        )

    with CaptureQueriesContext(connection) as queries:
        report = trial_adoption(Platform(operator), read.system.tenant.pk, read.plant.pk, now=NOW)

    assert len(queries) <= 35
    assert report.windows["30"].eligible_days == 30
    assert report.windows["14"].eligible_days == 14
    assert report.windows["7"].eligible_days == 7
