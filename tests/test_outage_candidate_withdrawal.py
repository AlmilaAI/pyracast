from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.forms.models import model_to_dict
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership
from pyracast.incidents.candidates import (
    ConfirmCandidate,
    LinkCandidate,
    RejectCandidate,
    review_candidate,
    sync_signals,
)
from pyracast.incidents.detection_state import (
    DetectionDataStatus,
    OutageDetectionScan,
    OutageReferenceDecision,
    OutageReferenceSource,
    current_outage_meter_revisions,
)
from pyracast.incidents.models import OutageCandidate, OutageCandidateEvidence, PlantIncident
from pyracast.method_forecasts.outage_reference_benchmark import scope_digest
from pyracast.method_forecasts.outage_runtime import (
    RECHECK,
    deliver_outage_detection,
)
from pyracast.plants.models import PlantConfiguration
from pyracast.plants.outage_signals import (
    DetectionCheckpoint,
    FrozenReference,
    ObservationWindow,
    OpenDerating,
    OutageSignal,
    initial_checkpoint,
    open_derating,
)
from tests.support.concurrency import behind_open_transaction
from tests.support.historical_production_identity import record_identity
from tests.support.incident_calibration import incident
from tests.support.meter_periods import attach, detach
from tests.support.metering import connect
from tests.support.outage_scan import (
    EARLIER_SATELLITE_MODEL,
    J1_STOP_AT_END,
    STOP_AT_END,
    benchmark,
    configuration_of,
    record_outage_reference,
    reference_models_of,
    reference_series,
    restart,
    scan_days,
)
from tests.support.plant_capacity import MORNING, CapacitySite
from tests.support.plant_capacity import capacity_site as capacity_site

pytestmark = pytest.mark.django_db(transaction=True)

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
SATELLITE = OutageReferenceSource.SATELLITE
SOLCAST = OutageReferenceSource.SOLCAST
CLAIM_AT = datetime(2026, 12, 10, 12, tzinfo=UTC)
DETECTED = datetime(2026, 12, 8, 6, tzinfo=UTC)
RECENT_DAYS = tuple(date(2026, 12, 1) + offset * DAY for offset in range(7))
OLD_DAYS = tuple(date(2026, 9, 29) + offset * DAY for offset in range(7))
STOP_DAYS = tuple(date(2026, 11, 2) + offset * DAY for offset in range(7))
REVIEWED_DAY = date(2026, 11, 12)
PARTLY_BACK = [(60.0, 25.0)] * 5


def at(day: date, hour: int) -> datetime:
    return datetime.combine(day, time(hour), UTC)


def clock(monkeypatch: pytest.MonkeyPatch, moment: datetime) -> None:
    monkeypatch.setattr(timezone, "now", lambda: moment)


def scope(
    configuration: PlantConfiguration, source: str, model: str, meter: int | None = None
) -> dict[str, object]:
    """The scope the detector writes into every signal's evidence."""
    return {
        "configuration_id": configuration.pk,
        "measurement_basis": configuration.measurement_basis,
        "meter_identity_revision_id": meter,
        "reference_source": source,
        "reference_model": model,
    }


def built(
    configuration: PlantConfiguration, source: str, meter: int | None = None
) -> dict[str, object]:
    return scope(configuration, source, reference_models_of(configuration)[source], meter)


def old_satellite(configuration: PlantConfiguration, meter: int | None = None) -> dict[str, object]:
    return scope(configuration, SATELLITE, EARLIER_SATELLITE_MODEL, meter)


def window(day: date, ratio: float, sources: tuple[str, ...]) -> ObservationWindow:
    begins, ends = at(day, 9).isoformat(), at(day, 12).isoformat()
    return ObservationWindow(
        day=day.isoformat(),
        begins=begins,
        ends=ends,
        actual_mwh=30 * ratio,
        expected_mwh=30,
        compared_hours=3,
        comparison_intervals=[[begins, ends]],
        deficit_intervals=[[begins, ends]] if ratio < 0.85 else [],
        satellite_ghi=[],
        reference_snapshot_ids=[],
        meter_sources=list(sources),
        meter_observation_ids=[],
        meter_snapshot_ids=[],
    )


def open_derating_state(days: tuple[date, ...], sources: tuple[str, ...]) -> DetectionCheckpoint:
    """A detector state holding a derating open over the days, against a healthy baseline."""
    return initial_checkpoint() | {
        "baseline": FrozenReference(factor=1.0, windows=[window(days[0] - 20 * DAY, 1.0, sources)]),
        "active": OpenDerating(
            start=at(days[0], 9).isoformat(),
            windows=[window(day, 0.6, sources) for day in days],
        ),
    }


def derating_state(
    configuration: PlantConfiguration, source: str, *, sources: tuple[str, ...] = ("manual",)
) -> DetectionCheckpoint:
    return open_derating_state(RECENT_DAYS, sources) | {
        "reference_source": source,
        "reference_model": reference_models_of(configuration)[source],
    }


def derating(
    evidence_scope: dict[str, object], *, days: tuple[date, ...] = RECENT_DAYS
) -> OutageSignal:
    """The derating the detector reports at DETECTED over the days, in a scope."""
    signal = open_derating(open_derating_state(days, ("manual",)), DETECTED)
    assert signal is not None
    return replace(signal, evidence=signal.evidence | evidence_scope)


def recovered_stop(evidence_scope: dict[str, object], day: date) -> OutageSignal:
    start, end = at(day, 9), at(day, 11)
    return OutageSignal(
        "short_stop",
        start,
        end,
        end,
        1,
        0,
        40,
        "recovered",
        {
            **evidence_scope,
            "meter_sources": ["manual"],
            "comparison_intervals": [[start.isoformat(), end.isoformat()]],
        },
        "fixture-v1",
    )


def record(
    site: CapacitySite, *signals: OutageSignal, evidence_end: datetime | None = None
) -> list[OutageCandidate]:
    sync_signals(
        site.plant.pk,
        signals=signals,
        evaluated_at=DETECTED,
        evidence_start=min(signal.starts_at for signal in signals),
        evidence_end=evidence_end
        or max(signal.ends_at or signal.observed_through for signal in signals),
    )
    return [
        OutageCandidate.objects.get(plant=site.plant, starts_at=signal.starts_at)
        for signal in signals
    ]


def meter_of(configuration: PlantConfiguration) -> int | None:
    return current_outage_meter_revisions(configuration).values_list("pk", flat=True).first()


def local_yesterday(configuration: PlantConfiguration) -> date:
    return CLAIM_AT.astimezone(ZoneInfo(configuration.timezone)).date() - DAY


def steering_scan(
    site: CapacitySite,
    *,
    source: str = SOLCAST,
    models: dict[str, str] | None = None,
    state: DetectionCheckpoint | None = None,
) -> OutageDetectionScan:
    """A scan caught up through yesterday under a decision for the current configuration and
    meter; the decision steers while its models are the current ones."""
    configuration = configuration_of(site)
    meter = meter_of(configuration)
    OutageReferenceDecision.objects.create(
        configuration=configuration,
        meter_identity_id=meter,
        source=source,
        evidence={"reference_models": models or reference_models_of(configuration)},
    )
    return OutageDetectionScan.objects.create(
        plant=site.plant,
        configuration=configuration,
        next_scan_at=CLAIM_AT,
        processed_through=local_yesterday(configuration),
        data_status=DetectionDataStatus.AVAILABLE,
        checkpoint={
            "detector": state or initial_checkpoint() | reference_series(configuration, source),
            "meter_identity": meter,
        },
    )


def waiting_scan(site: CapacitySite) -> OutageDetectionScan:
    return OutageDetectionScan.objects.create(
        plant=site.plant,
        configuration=configuration_of(site),
        next_scan_at=CLAIM_AT,
        data_status=DetectionDataStatus.REFERENCE_UNVERIFIED,
        checkpoint={"detector": initial_checkpoint(), "meter_identity": None},
    )


def claim(monkeypatch: pytest.MonkeyPatch, scan: OutageDetectionScan, moment: datetime) -> None:
    clock(monkeypatch, moment)
    OutageDetectionScan.objects.filter(pk=scan.pk).update(next_scan_at=moment)
    deliver_outage_detection(scan.pk)


def record_reference(site: CapacitySite, source: OutageReferenceSource, now: datetime) -> None:
    """Record a benchmark of the configuration's current series that selects the source."""
    configuration = configuration_of(site)
    meter = meter_of(configuration)
    record_outage_reference(
        site.plant.pk,
        configuration_id=configuration.pk,
        meter_identity_id=meter,
        benchmark=replace(
            benchmark(source),
            scope_sha256=scope_digest(site.plant.pk, configuration.pk, meter),
            reference_models=reference_models_of(configuration),
        ),
        now=now,
    )


def reconfigure(site: CapacitySite) -> PlantConfiguration:
    """Record a changed production start, which makes a new current configuration."""
    configuration = configuration_of(site)
    response = site.client.put(
        site.plant_url,
        {
            "name": site.plant.name,
            "production_start": (configuration.production_start - DAY).isoformat(),
            "expected_revision": site.plant.parameters_revision,
        },
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    current = configuration_of(site)
    assert current.pk != configuration.pk
    return current


def viewer_of(site: CapacitySite) -> Client:
    viewer = User.objects.create(username="viewer")
    Membership.objects.create(tenant=site.system.tenant, user=viewer)
    client = Client()
    client.force_login(viewer)
    return client


def pending_listed(client: Client, site: CapacitySite) -> list[dict[str, Any]]:
    response = client.get(f"{site.plant_url}outage-candidates/")
    assert response.status_code == 200, response.content
    return [row for row in response.json()["results"] if row["review_status"] == "pending"]


def confirmed_outage(candidate: OutageCandidate, revision: int) -> dict[str, Any]:
    return {
        "expected_revision": revision,
        "kind": "inverter",
        "title": "Verified loss",
        "notes": "",
        "starts_at": (candidate.starts_at + HOUR / 2).isoformat(),
        "ends_at": (candidate.starts_at + HOUR).isoformat(),
        "effect": "plant_stopped",
    }


def review_body(action: str, candidate: OutageCandidate, revision: int) -> dict[str, Any]:
    if action == "confirm":
        return confirmed_outage(candidate, revision)
    if action == "link":
        return {"expected_revision": revision, "incident_id": 1}
    return {"expected_revision": revision, "reason": "Known meter test"}


def review(
    client: Client, site: CapacitySite, candidate: OutageCandidate, action: str, revision: int
) -> Any:
    return client.post(
        f"{site.plant_url}outage-candidates/{candidate.pk}/{action}/",
        review_body(action, candidate, revision),
        content_type="application/json",
    )


def decide(site: CapacitySite, candidate: OutageCandidate, action: str) -> OutageCandidate:
    system = site.system
    decision: ConfirmCandidate | LinkCandidate | RejectCandidate
    if action == "confirm":
        decision = ConfirmCandidate(
            {
                "kind": "inverter",
                "title": "Verified loss",
                "notes": "",
                "starts_at": candidate.starts_at,
                "ends_at": candidate.starts_at + HOUR,
                "effect": "plant_stopped",
                "stations_out": [],
                "available_dc_mw": None,
            }
        )
    elif action == "link":
        outage = incident(system, site.plant, candidate.starts_at, candidate.starts_at + HOUR)
        decision = LinkCandidate(outage.pk)
    else:
        decision = RejectCandidate("Known meter test")
    return review_candidate(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        site.plant.pk,
        candidate_id=candidate.pk,
        expected_revision=candidate.revision,
        decision=decision,
    )


def stored(row: OutageCandidate) -> dict[str, Any]:
    return model_to_dict(OutageCandidate.objects.get(pk=row.pk))


def without(values: dict[str, Any], *fields: str) -> dict[str, Any]:
    return {key: value for key, value in values.items() if key not in fields}


def support_of(row: OutageCandidate) -> list[tuple[int, object]]:
    return list(
        OutageCandidateEvidence.objects.filter(candidate=row)
        .order_by("revision")
        .values_list("revision", "support")
    )


@dataclass(frozen=True)
class ProductionShaped:
    renamed_series: list[OutageCandidate]
    open_derating: OutageCandidate
    rejected: OutageCandidate
    scan: OutageDetectionScan


def production_shaped(site: CapacitySite) -> ProductionShaped:
    """An earlier configuration's seven recovered stops and stale derating of the renamed
    satellite series, its open Solcast derating, and a rejected stop of the renamed series; the
    current configuration waits for a recorded reference."""
    earlier = configuration_of(site)
    renamed = old_satellite(earlier)
    renamed_series = record(
        site,
        *(recovered_stop(renamed, day) for day in STOP_DAYS),
        derating(renamed, days=OLD_DAYS),
    )
    assert renamed_series[-1].status == "stale"
    [open_one] = record(site, derating(built(earlier, SOLCAST)))
    assert open_one.status == "ongoing"
    [rejected] = record(site, recovered_stop(renamed, REVIEWED_DAY))
    rejected = decide(site, rejected, "reject")
    reconfigure(site)
    return ProductionShaped(renamed_series, open_one, rejected, waiting_scan(site))


def test_a_waiting_plants_scan_retires_the_renamed_series_and_marks_the_open_derating_out_of_date(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = capacity_site
    shaped = production_shaped(site)
    before = {row.pk: stored(row) for row in (*shaped.renamed_series, shaped.open_derating)}
    rejected = stored(shaped.rejected)
    viewer = viewer_of(site)

    claim(monkeypatch, shaped.scan, CLAIM_AT)

    [listed] = pending_listed(viewer, site)
    derating_row = shaped.open_derating
    assert (listed["id"], listed["status"]) == (derating_row.pk, "stale")
    assert listed["revision"] == derating_row.revision + 1
    assert without(stored(derating_row), "status", "revision") == without(
        before[derating_row.pk], "status", "revision"
    )
    for row in shaped.renamed_series:
        assert stored(row) == before[row.pk] | {"retired_at": CLAIM_AT}
    assert stored(shaped.rejected) == rejected
    admin = site.client
    for action in ("confirm", "link", "reject"):
        response = review(
            admin, site, shaped.renamed_series[0], action, shaped.renamed_series[0].revision
        )
        assert response.status_code == 404, response.content
        assert response.json()["code"] == "not_found"
    assert not PlantIncident.objects.filter(plant=site.plant).exists()
    after_first = {row.pk: stored(row) for row in OutageCandidate.objects.filter(plant=site.plant)}

    claim(monkeypatch, shaped.scan, CLAIM_AT + RECHECK)

    assert {
        row.pk: stored(row) for row in OutageCandidate.objects.filter(plant=site.plant)
    } == after_first


def test_a_scan_waiting_for_its_meter_retires_the_renamed_series_and_keeps_its_open_derating(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = capacity_site
    attach(monkeypatch, site.plant, site.system.admin, MORNING - 30 * DAY)
    configuration = configuration_of(site)
    meter = meter_of(configuration)
    assert meter is not None
    scan = steering_scan(site)
    [renamed, open_one] = record(
        site,
        recovered_stop(old_satellite(configuration, meter), STOP_DAYS[0]),
        derating(built(configuration, SOLCAST, meter)),
    )
    detach(monkeypatch, site.plant, site.system.admin, CLAIM_AT - HOUR)
    waited = OutageDetectionScan.objects.get(pk=scan.pk)

    claim(monkeypatch, scan, CLAIM_AT)

    scan.refresh_from_db()
    assert (scan.next_scan_at, scan.claimed_until) == (CLAIM_AT + RECHECK, None)
    assert (scan.processed_through, scan.checkpoint) == (
        waited.processed_through,
        waited.checkpoint,
    )
    renamed.refresh_from_db()
    assert renamed.retired_at == CLAIM_AT
    assert stored(open_one) == model_to_dict(open_one)


def test_recording_a_reference_retires_the_renamed_series_before_any_scan(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = capacity_site
    shaped = production_shaped(site)
    viewer = viewer_of(site)
    clock(monkeypatch, CLAIM_AT)

    restart("reference", site, now=CLAIM_AT)

    [listed] = pending_listed(viewer, site)
    assert (listed["id"], listed["status"]) == (shaped.open_derating.pk, "stale")
    assert listed["revision"] == shaped.open_derating.revision + 1
    for row in shaped.renamed_series:
        row.refresh_from_db()
        assert row.retired_at == CLAIM_AT


def test_recording_the_identical_reference_again_retires_the_renamed_series(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = capacity_site
    clock(monkeypatch, CLAIM_AT)
    restart("reference", site, now=CLAIM_AT)
    held = OutageDetectionScan.objects.get(plant=site.plant)
    [renamed] = record(site, recovered_stop(old_satellite(configuration_of(site)), STOP_DAYS[0]))

    restart("reference", site, now=CLAIM_AT)

    assert OutageReferenceDecision.objects.filter(configuration__plant=site.plant).count() == 1
    assert OutageDetectionScan.objects.get(pk=held.pk).checkpoint == held.checkpoint
    renamed.refresh_from_db()
    assert renamed.retired_at == CLAIM_AT


def unevaluated_derating(
    site: CapacitySite, monkeypatch: pytest.MonkeyPatch, why: str
) -> tuple[OutageCandidate, OutageDetectionScan]:
    if why == "earlier_configuration":
        [row] = record(site, derating(built(configuration_of(site), SOLCAST)))
        reconfigure(site)
        return row, steering_scan(site)
    if why == "earlier_meter":
        connection = connect(site.plant, site.system.admin)
        configuration = configuration_of(site)
        [row] = record(site, derating(built(configuration, SOLCAST, meter_of(configuration))))
        connection.revision += 1
        connection.provider_plant_id += 1
        connection.eic = "40X000000000002P"
        record_identity(monkeypatch, connection, MORNING)
        assert meter_of(configuration) != row.evidence["meter_identity_revision_id"]
        return row, steering_scan(site)
    configuration = configuration_of(site)
    if why == "void_decision":
        [row] = record(site, derating(built(configuration, SOLCAST)))
        void = reference_models_of(configuration) | {SATELLITE: EARLIER_SATELLITE_MODEL}
        return row, steering_scan(site, models=void)
    if why == "unnamed_meter":
        unnamed = built(configuration, SOLCAST)
        del unnamed["meter_identity_revision_id"]
        [row] = record(site, derating(unnamed))
        assert "meter_identity_revision_id" not in row.evidence
        return row, steering_scan(site)
    assert why == "other_source"
    [row] = record(site, derating(built(configuration, SATELLITE)))
    return row, steering_scan(site, source=SOLCAST)


@pytest.mark.parametrize(
    "why",
    ["earlier_configuration", "earlier_meter", "void_decision", "other_source", "unnamed_meter"],
)
def test_an_open_derating_no_scan_evaluates_reads_out_of_date_and_stays_reviewable(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    site = capacity_site
    row, scan = unevaluated_derating(site, monkeypatch, why)
    before, support = model_to_dict(row), support_of(row)
    viewer = viewer_of(site)

    claim(monkeypatch, scan, CLAIM_AT)

    after = stored(row)
    assert (after["status"], after["revision"]) == ("stale", row.revision + 1)
    assert (after["review_status"], after["retired_at"]) == ("pending", None)
    assert without(after, "status", "revision") == without(before, "status", "revision")
    assert support_of(row) == support
    admin = site.client
    changed = review(admin, site, row, "confirm", row.revision)
    assert changed.status_code == 409, changed.content
    assert (changed.json()["current"]["status"], changed.json()["current"]["revision"]) == (
        "stale",
        row.revision + 1,
    )
    assert review(viewer, site, row, "confirm", row.revision + 1).status_code == 403
    accepted = review(admin, site, row, "confirm", row.revision + 1)
    assert accepted.status_code == 200, accepted.content
    assert accepted.json()["review_status"] == "confirmed"
    assert PlantIncident.objects.filter(plant=site.plant).count() == 1


@pytest.mark.parametrize(
    "sources", [("manual",), ("realtime_generation",)], ids=["manual", "unpinned_provider"]
)
def test_the_scan_continues_its_own_open_derating_on_the_same_row(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch, sources: tuple[str, ...]
) -> None:
    site = capacity_site
    configuration = configuration_of(site)
    scan = steering_scan(site, state=derating_state(configuration, SOLCAST, sources=sources))
    claim(monkeypatch, scan, CLAIM_AT)
    [row] = OutageCandidate.objects.filter(plant=site.plant)
    assert (row.status, row.evidence["meter_identity_revision_id"]) == ("ongoing", None)
    assert row.evidence["meter_sources"] == list(sources)

    claim(monkeypatch, scan, CLAIM_AT + RECHECK)
    claim(monkeypatch, scan, CLAIM_AT + 2 * RECHECK)

    [continued] = OutageCandidate.objects.filter(plant=site.plant)
    assert (continued.pk, continued.status, continued.revision) == (row.pk, "ongoing", row.revision)


def test_ended_candidates_of_a_built_series_and_reviewed_ones_are_untouched(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = capacity_site
    earlier = configuration_of(site)
    ended = record(
        site,
        recovered_stop(built(earlier, SOLCAST), STOP_DAYS[0]),
        derating(built(earlier, SATELLITE), days=OLD_DAYS),
    )
    assert [row.status for row in ended] == ["recovered", "stale"]
    renamed = old_satellite(earlier)
    reviewed = [
        decide(site, row, action)
        for row, action in zip(
            record(site, *(recovered_stop(renamed, day) for day in STOP_DAYS[2:5])),
            ("confirm", "link", "reject"),
            strict=True,
        )
    ]
    rows = [*ended, *reviewed]
    kept = [model_to_dict(row) for row in rows]
    reconfigure(site)
    scan = steering_scan(site)

    claim(monkeypatch, scan, CLAIM_AT)
    claim(monkeypatch, scan, CLAIM_AT + RECHECK)

    assert [stored(row) for row in rows] == kept


def test_a_wait_marks_the_open_derating_out_of_date_and_the_detector_resumes_it(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = capacity_site
    configuration = configuration_of(site)
    current = reference_models_of(configuration)
    yesterday = local_yesterday(configuration)
    scan = steering_scan(
        site,
        models=current | {SATELLITE: EARLIER_SATELLITE_MODEL},
        state=derating_state(configuration, SOLCAST),
    )
    OutageDetectionScan.objects.filter(pk=scan.pk).update(processed_through=yesterday - DAY)
    [row] = record(site, derating(built(configuration, SOLCAST)), evidence_end=DETECTED)
    assert row.evidence_end > row.observed_through
    scan_days(monkeypatch, {yesterday: [(60.0, 36.0)] * 5})

    claim(monkeypatch, scan, CLAIM_AT)

    row.refresh_from_db()
    assert (row.status, row.retired_at) == ("stale", None)
    clock(monkeypatch, CLAIM_AT + HOUR)
    record_reference(site, SOLCAST, CLAIM_AT + HOUR)
    claim(monkeypatch, scan, CLAIM_AT + 2 * HOUR)

    [resumed] = OutageCandidate.objects.filter(plant=site.plant)
    assert (resumed.pk, resumed.status, resumed.retired_at) == (row.pk, "ongoing", None)
    assert resumed.observed_through > row.observed_through


@pytest.mark.parametrize("missing", ["reference_model", "configuration_id"])
def test_a_candidate_whose_evidence_names_no_series_is_retired(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    site = capacity_site
    named = built(configuration_of(site), SOLCAST)
    del named[missing]
    [unnamed] = record(site, recovered_stop(named, STOP_DAYS[0]))
    scan = steering_scan(site)

    claim(monkeypatch, scan, CLAIM_AT)

    unnamed.refresh_from_db()
    assert unnamed.retired_at == CLAIM_AT


def test_a_reject_committed_while_the_scan_waits_is_kept(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = capacity_site
    [renamed] = record(site, recovered_stop(old_satellite(configuration_of(site)), STOP_DAYS[0]))
    scan = waiting_scan(site)
    clock(monkeypatch, CLAIM_AT)

    rejected, _ = behind_open_transaction(
        lambda: decide(site, renamed, "reject"), lambda: deliver_outage_detection(scan.pk)
    )

    assert stored(renamed) == model_to_dict(rejected)
    assert (rejected.review_status, rejected.retired_at) == ("rejected", None)


def test_a_confirm_waiting_behind_a_scan_that_retires_the_candidate_finds_nothing(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = capacity_site
    [renamed] = record(site, recovered_stop(old_satellite(configuration_of(site)), STOP_DAYS[0]))
    scan = waiting_scan(site)
    clock(monkeypatch, CLAIM_AT)

    _, response = behind_open_transaction(
        lambda: deliver_outage_detection(scan.pk),
        lambda: review(site.client, site, renamed, "confirm", renamed.revision),
    )

    assert response.status_code == 404, response.content
    assert not PlantIncident.objects.filter(plant=site.plant).exists()


def test_a_confirm_waiting_behind_a_scan_that_marks_the_candidate_out_of_date_is_refused(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = capacity_site
    [open_one] = record(site, derating(built(configuration_of(site), SOLCAST)))
    scan = waiting_scan(site)
    clock(monkeypatch, CLAIM_AT)

    _, response = behind_open_transaction(
        lambda: deliver_outage_detection(scan.pk),
        lambda: review(site.client, site, open_one, "confirm", open_one.revision),
    )

    assert response.status_code == 409, response.content
    assert response.json()["current"]["revision"] == open_one.revision + 1
    assert not PlantIncident.objects.filter(plant=site.plant).exists()


@pytest.mark.parametrize(
    ("stop_day", "next_day", "status"),
    [(STOP_AT_END, PARTLY_BACK, "ongoing"), (J1_STOP_AT_END, [], "stale")],
    ids=["hours compared again", "no hour compared"],
)
def test_an_open_stop_marked_out_of_date_in_a_wait_is_ongoing_once_hours_are_compared(
    capacity_site: CapacitySite,
    monkeypatch: pytest.MonkeyPatch,
    stop_day: list[tuple[float, float]],
    next_day: list[tuple[float, float]],
    status: str,
) -> None:
    site = capacity_site
    configuration = configuration_of(site)
    yesterday = local_yesterday(configuration)
    scan_days(monkeypatch, {yesterday - DAY: stop_day, yesterday: next_day})
    scan = steering_scan(site)
    OutageDetectionScan.objects.filter(pk=scan.pk).update(processed_through=yesterday - 2 * DAY)
    claim(monkeypatch, scan, CLAIM_AT - DAY)
    [row] = OutageCandidate.objects.filter(plant=site.plant)
    assert (row.kind, row.status) == ("short_stop", "ongoing")
    decisions = OutageReferenceDecision.objects.filter(configuration=configuration)
    current = decisions.get().evidence
    decisions.update(
        evidence={
            "reference_models": reference_models_of(configuration)
            | {SATELLITE: EARLIER_SATELLITE_MODEL}
        }
    )
    claim(monkeypatch, scan, CLAIM_AT - DAY + RECHECK)
    row.refresh_from_db()
    assert row.status == "stale"

    decisions.update(evidence=current)
    claim(monkeypatch, scan, CLAIM_AT)

    row.refresh_from_db()
    assert (row.status, row.ends_at) == (status, None)
