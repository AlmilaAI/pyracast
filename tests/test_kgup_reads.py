from copy import copy
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.epias import TIMEZONE
from pyracast.incidents.models import PlantIncident
from pyracast.incidents.operations import finish_incident, save_incident
from pyracast.method_forecasts import runtime
from pyracast.method_forecasts.kgup_reads import KgupDay, kgup_forecast_days
from pyracast.method_forecasts.models import MethodCheck, MethodSlotJob, SlotStatus
from pyracast.plants.models import (
    RESERVE_FOR,
    IssueVersionReason,
    MeasurementBasis,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueVersion,
    Plant,
)
from tests.support.domain import NOW
from tests.support.invariants import stored_again
from tests.support.method_issues import pending_slot
from tests.support.series_reads import SeriesReads, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)
HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)
EPS = datetime.resolution


def _local(offset: int, clock: time) -> datetime:
    return datetime.combine(local_day(offset), clock, TIMEZONE)


def _slot(plant: Plant, slot_at: datetime) -> MethodSlotJob:
    existing = MethodSlotJob.objects.filter(plant=plant, slot_at=slot_at).first()
    if existing is not None:
        return existing
    return pending_slot(plant, slot_at)


def _publish_check(issue: MethodIssue, finished_at: datetime) -> MethodCheck:
    job = _slot(issue.plant, issue.reference_at)
    return MethodCheck.objects.create(
        job=job,
        check_at=finished_at,
        started_at=finished_at,
        finished_at=finished_at,
        runs=[],
        issued=[
            {
                "day": issue.target_date.isoformat(),
                "label": issue.slot_at.astimezone(UTC).isoformat(),
            }
        ],
        late_days=[],
        meter_day_complete=True,
    )


def _published_issue(
    read: SeriesReads,
    offset: int,
    *,
    slot_at: datetime | None = None,
    issued_at: datetime | None = None,
    finished_at: datetime | None = None,
    **kwargs: Any,
) -> MethodIssue:
    at = slot_at or _local(offset - 1, time(9))
    stamped = issued_at or at
    row = read.issue(offset, slot_at=at, issued_at=stamped, **kwargs)
    _publish_check(row, finished_at or stamped)
    return row


def _incident(
    read: SeriesReads,
    starts_at: datetime,
    ends_at: datetime,
    *,
    effect: str = "plant_stopped",
    available_dc_mw: float | None = None,
) -> PlantIncident:
    return save_incident(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind="inverter",
        title="Outage",
        notes="",
        starts_at=starts_at,
        ends_at=ends_at,
        effect=effect,
        stations_out=[],
        available_dc_mw=available_dc_mw,
    )


def _version(
    issue: MethodIssue,
    committed_at: datetime,
    *,
    number: int = 1,
    power_mw: float = 30.0,
) -> MethodIssueVersion:
    assert issue.payloads
    payload = copy(issue.payloads["60"])
    intervals = [dict(row) for row in payload["intervals"]]
    for row in intervals:
        if row["energy_mwh"]:
            row["energy_mwh"] = power_mw
            row["mean_power_mw"] = power_mw
    payload["intervals"] = intervals
    payload["energy_mwh"] = sum(row["energy_mwh"] or 0.0 for row in intervals)
    if payload.get("daylight"):
        payload["daylight"] = {**payload["daylight"], "energy_mwh": payload["energy_mwh"]}
    steps = [
        {**step, "power_mw": power_mw if step["power_mw"] else 0.0} for step in (issue.steps or ())
    ]
    return MethodIssueVersion.objects.create(
        plant=issue.plant,
        issue=issue,
        capacity_id=issue.capacity_id,
        version_number=number,
        call_fingerprint=f"{issue.pk:032x}{number:032x}",
        day_fingerprint=f"{issue.pk:032x}{number:032x}",
        calculated_at=committed_at,
        committed_at=committed_at,
        reason=IssueVersionReason.OUTAGE_RECORD,
        payloads={"60": payload},
        steps=steps,
        stages=issue.stages,
        inputs=issue.inputs,
        diagnostics=issue.diagnostics,
    )


def test_gate_boundary_round_precedence_and_version_cutoffs(series_reads: SeriesReads) -> None:
    read = series_reads
    day = local_day(-1)
    gate = _local(-2, time(15, 30))

    early = _published_issue(read, -1, slot_at=_local(-2, time(9)), power_mw=20)
    # A later revision of an older round cannot promote it over a newer eligible round.
    _version(early, gate - 2 * EPS, number=1, power_mw=21)

    latest = _published_issue(
        read, -1, slot_at=gate - 5 * MINUTE, issued_at=gate - 4 * MINUTE, power_mw=25
    )
    standing = _version(latest, gate - EPS, number=1, power_mw=30)
    # At exact G and G + 1 us: excluded.
    _version(latest, gate, number=2, power_mw=31)
    _version(latest, gate + EPS, number=3, power_mw=32)
    # Round published at exact G: excluded; earlier eligible round remains standing.
    _published_issue(
        read,
        -1,
        slot_at=gate - 2 * MINUTE,
        issued_at=gate - MINUTE,
        finished_at=gate,
        power_mw=40,
    )

    def pick(at: datetime) -> KgupDay:
        return kgup_forecast_days(read.plant, day, day, at)[day]

    # At G - 2 us, standing version (at G - 1 us) is not yet known -> base of latest round stands.
    before = pick(gate - 2 * EPS)
    assert before.status == "live_on_time"
    assert before.selected is not None
    assert before.selected.forecast_id == latest.pk
    assert before.selected.version_id is None
    assert before.selected.intervals is not None
    assert before.selected.intervals[(_local(-1, time(12)), _local(-1, time(13)))] == Decimal("25")

    # At G - 1 us and after G: standing version at G - 1 us wins.
    chosen = pick(gate - EPS)
    assert chosen.status == "live_on_time"
    assert chosen.selected is not None
    assert chosen.selected.forecast_id == latest.pk
    assert chosen.selected.version_id == standing.pk
    assert chosen.available_at == gate - EPS
    assert chosen.selected.intervals is not None
    assert chosen.selected.intervals[(_local(-1, time(12)), _local(-1, time(13)))] == Decimal("30")
    assert pick(NOW) == chosen

    copies = kgup_forecast_days(read.plant, day, day, NOW, check_copies=True)[day]
    assert copies.selected == chosen.selected
    # Round 2 replaces round 1 immediately; copy checks keep earlier states visible before it.
    assert len(copies.alternatives) == 2


def test_publication_evidence_retries_failed_and_late_jobs(series_reads: SeriesReads) -> None:
    read = series_reads
    offset = 36
    day = local_day(offset)
    gate = _local(offset - 1, time(15, 30))
    at = gate - HOUR
    issue = read.issue(offset, slot_at=at, issued_at=at)
    job = _slot(read.plant, at)

    def pick() -> KgupDay:
        return kgup_forecast_days(read.plant, day, day, gate + HOUR)[day]

    # issued_at alone, retrying job, and failed job never establish publication evidence.
    assert pick().status == "missing"
    runtime._wait_until(job, gate, error="retry")
    assert pick().status == "missing"
    runtime._end(job, SlotStatus.FAILED, gate)
    assert pick().status == "missing"

    # Matching day check before G establishes evidence.
    _publish_check(issue, gate - EPS)
    assert pick().status == "live_on_time"
    assert pick().available_at == gate - EPS

    # Refresh finishing at exact G is late; earlier round stands.
    later = at + 10 * MINUTE
    read.issue(offset, slot_at=later, issued_at=later)
    refresh_late = _slot(read.plant, later)
    runtime._end(refresh_late, SlotStatus.SUCCEEDED, gate)
    late_pick = pick()
    assert late_pick.selected is not None
    assert late_pick.selected.forecast_id == issue.pk

    # Refresh finishing strictly before G supersedes.
    last = at + 20 * MINUTE
    newest = read.issue(offset, slot_at=last, issued_at=last)
    runtime._end(_slot(read.plant, last), SlotStatus.SUCCEEDED, last + EPS)
    selected = pick()
    assert selected.selected is not None
    assert selected.selected.forecast_id == newest.pk
    assert selected.available_at == last + EPS


def test_partial_day_preserves_valid_hours_while_malformed_is_invalid(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    day = local_day(-1)
    row = _published_issue(read, -1, power_mw=24)
    assert row.payloads
    payload = row.payloads["60"]
    # Drop hour 13 so day_total is None while hour 12 stays valid.
    for item in payload["intervals"]:
        if datetime.fromisoformat(item["start"]).astimezone(TIMEZONE).hour == 13:
            item["energy_mwh"] = None
            item["mean_power_mw"] = None
            item["complete"] = False
    payload["energy_mwh"] = None
    payload["complete"] = False
    if payload.get("daylight"):
        payload["daylight"]["energy_mwh"] = None
        payload["daylight"]["complete"] = False
    stored_again(row)

    # Sales scoring keeps partial days excluded; Forecast (allow_partial=True) keeps valid hours.
    strict = kgup_forecast_days(read.plant, day, day, NOW)[day]
    assert strict.status == "invalid_forecast"
    assert strict.selected is None

    picked = kgup_forecast_days(read.plant, day, day, NOW, allow_partial=True)[day]
    assert picked.status == "live_on_time"
    assert picked.selected is not None
    assert picked.selected.intervals is not None
    assert picked.selected.intervals[(_local(-1, time(12)), _local(-1, time(13)))] == Decimal("24")
    assert (_local(-1, time(13)), _local(-1, time(14))) not in picked.selected.intervals

    # Corrupt a newer round -> invalid_forecast (does not silently fall back to older round).
    _published_issue(
        read, -1, slot_at=_local(-2, time(10)), issued_at=_local(-2, time(10)), repeated_hour=12
    )
    assert (
        kgup_forecast_days(read.plant, day, day, NOW, allow_partial=True)[day].status
        == "invalid_forecast"
    )


def test_stops_losses_and_cancellation_around_gate_single_and_multi_day(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = series_reads
    day = local_day(-1)
    gate = _local(-2, time(15, 30))
    noon = _local(-1, time(12))
    _published_issue(read, -1, power_mw=24)

    monkeypatch.setattr(timezone, "now", lambda: gate - MINUTE)
    stop = _incident(read, noon, noon + HOUR)
    _incident(read, noon - HOUR, noon, effect="reduced_capacity", available_dc_mw=10)

    monkeypatch.setattr(timezone, "now", lambda: gate + MINUTE)
    finish_incident(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        incident_id=stop.pk,
        expected_revision=stop.revision,
        cancel=True,
    )
    _incident(read, noon + HOUR, noon + 2 * HOUR)

    single = kgup_forecast_days(read.plant, day, day, NOW)[day]
    multi = kgup_forecast_days(read.plant, day - timedelta(days=1), day, NOW)[day]
    assert single == multi
    assert single.status == "live_on_time"
    assert noon - HOUR not in single.forecast
    assert single.forecast[noon] == 0
    assert single.forecast[noon + HOUR] == 24


def test_excludes_reserves_older_methods_shadow_and_wrong_basis(series_reads: SeriesReads) -> None:
    read = series_reads
    day = local_day(-1)
    base = _published_issue(read, -1, power_mw=20)

    def newer(hour: int, **kwargs: Any) -> MethodIssue:
        at = _local(-2, time(hour))
        return _published_issue(read, -1, slot_at=at, issued_at=at, **kwargs)

    stored_again(newer(10), diagnostics={RESERVE_FOR: ["open-blend-v7"]})
    stored_again(newer(11), version="open-blend-v6")
    stored_again(newer(12), origin=MethodIssueOrigin.SHADOW)
    wrong = newer(13)
    configuration = copy(wrong.configuration)
    assert configuration
    configuration.pk = None
    configuration.revision += 1
    configuration.measurement_basis = MeasurementBasis.AC_GENERATION
    configuration.save(force_insert=True)
    stored_again(wrong, configuration=configuration)

    picked = kgup_forecast_days(read.plant, day, day, NOW)[day]
    assert picked.status == "live_on_time"
    assert picked.selected is not None
    assert picked.selected.forecast_id == base.pk
