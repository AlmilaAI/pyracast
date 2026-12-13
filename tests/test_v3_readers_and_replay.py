import json
from decimal import Decimal
from io import StringIO
from types import MappingProxyType
from typing import Any, cast

import pytest
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db.models import OuterRef
from django.test import Client

from pyracast.forecast_method import method
from pyracast.forecast_method.contract import MethodInput, MethodOutput
from pyracast.forecasts.models import CollectionJob
from pyracast.incidents.candidates import sync_signals
from pyracast.incidents.detection_state import OutageReferenceDecision, OutageReferenceSource
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts import issue
from pyracast.method_forecasts.models import UnitOutcome
from pyracast.method_forecasts.outage_shadow import evaluate_outage_shadow
from pyracast.method_forecasts.retrospective import (
    computable_period,
    issue_keys,
    start_retrospective,
)
from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.plants.capacity import CapacityArray, Row, record_capacity
from pyracast.plants.issue_choice import chosen_days
from pyracast.plants.issued_forecasts import (
    day_ahead_issues,
    issue_options,
    issued_days,
    latest_current_issue_at,
    plans_with_issue_ids,
)
from pyracast.plants.models import (
    ArrayPlacement,
    CapacityOrigin,
    MeasurementBasis,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    MountKind,
    PlantProductionPlan,
    ProductionPlanSource,
    ThermalClass,
)
from pyracast.plants.outage_signals import OutageSignal
from pyracast.regions.models import Region
from tests.support.forecast_replay import hourly_method
from tests.support.method_issues import (
    HISTORY_FROM,
    TRACKING_ARRAYS,
    capacity_of,
    enroll,
    neutral_plant,
    pending_slot,
)
from tests.support.morning import (
    AFTER,
    DAY,
    HOUR,
    MINUTE,
    REFERENCE,
    TICK,
    TODAY,
    TOMORROW,
    Morning,
)
from tests.support.morning import morning as morning
from tests.support.notifications import attached_sheet
from tests.support.outage_scan import decision_evidence

pytestmark = pytest.mark.django_db(transaction=True)

FORBIDDEN_METHOD_STRINGS = (
    "open-blend-v4",
    "Open Blend v4",
    "open-blend-v3",
    "Open Blend v3",
    "open-blend-v2",
    "Open Blend v2",
)


def _stub_both_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    versions = MappingProxyType(
        {
            "open-blend-v2": hourly_method("open-blend-v2", None, share=0.5),
            "open-blend-v3": hourly_method("open-blend-v3", None, share=0.75),
            "open-blend-v4": hourly_method("open-blend-v4", None, share=1.0),
        }
    )

    def forecast(version: str, inputs: MethodInput) -> MethodOutput:
        return versions[version](inputs)

    from pyracast.method_forecasts.assemble import ZERO_HISTORY_THRESHOLDS

    monkeypatch.setattr(method, "VERSIONS", versions)
    monkeypatch.setattr(issue, "VERSIONS", versions)
    monkeypatch.setattr(issue, "forecast", forecast)
    monkeypatch.setattr(issue, "HISTORY_THRESHOLDS", ZERO_HISTORY_THRESHOLDS)


def _declared_fixed_arrays() -> tuple[CapacityArray, ...]:
    return (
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


def _run_replay_json(
    username: str, plant_id: int, first_day: str, last_day: str, *extra: str
) -> dict[str, Any]:
    out = StringIO()
    call_command(
        "replay_forecast_method",
        "--username",
        username,
        "--plant-id",
        str(plant_id),
        "--from",
        first_day,
        "--to",
        last_day,
        *extra,
        "--json",
        stdout=out,
    )
    return cast(dict[str, Any], json.loads(out.getvalue()))


def test_all_readers_retrospective_and_replay_follow_plant_series(morning: Morning) -> None:
    _stub_both_versions(morning.monkeypatch)

    # Part A: Fixed roof plant issuing open-blend-v4.
    fixed_arrays = _declared_fixed_arrays()
    record_capacity(
        morning.plant,
        (Row(1, HISTORY_FROM, 70.0, 92.0, arrays=fixed_arrays),),
        actor=morning.system.admin,
        origin=CapacityOrigin.PLATFORM,
        recorded_at=REFERENCE - 3 * DAY,
        revision=capacity_of(morning.plant).revision + 1,
    )
    morning.now = REFERENCE - HOUR
    morning.meter_day(TODAY - 2 * DAY, 15.0)
    morning.meter_day(TODAY - DAY, 18.0)
    morning.hold_previous()
    morning.cycle(REFERENCE + TICK, deliver=False)
    deliver_method_issue(morning.job().pk)

    rows = list(morning.rows())
    assert [(row.target_date, row.version, row.status) for row in rows] == [
        (TODAY, "open-blend-v4", "issued"),
        (TOMORROW, "open-blend-v4", "issued"),
        (AFTER, "open-blend-v4", "issued"),
    ]
    tomorrow_row = rows[1]

    # Readers: issued_days, issue_options, chosen_days, latest_current_issue_at, day_ahead_issues.
    known_at = REFERENCE + TICK
    issued = issued_days(morning.plant.pk, TODAY, AFTER, known_by=known_at)
    assert set(issued) == {TODAY, TOMORROW, AFTER}
    assert all(item.issue.version == "open-blend-v4" for item in issued.values())

    options = issue_options(
        morning.plant.pk, (TODAY, TOMORROW, AFTER), known_by=known_at, today=TODAY
    )
    assert set(options) == {TODAY, TOMORROW, AFTER}
    chosen = chosen_days(morning.plant, TODAY, AFTER, now=known_at, production=lambda _: None)
    assert all(
        entry.issue is not None and entry.issue.version == "open-blend-v4"
        for entry in chosen.values()
    )

    latest_at = (
        Region.objects.filter(pk=morning.system.region.pk)
        .annotate(latest=latest_current_issue_at(OuterRef("pk")))
        .values_list("latest", flat=True)
        .get()
    )
    assert latest_at == tomorrow_row.issued_at

    day_ahead = day_ahead_issues(morning.plant.pk, {TOMORROW: tomorrow_row.cutoff_at})
    assert TOMORROW in day_ahead
    assert day_ahead[TOMORROW].pk == tomorrow_row.pk

    PlantProductionPlan.objects.create(
        plant=morning.plant,
        target_date=TOMORROW,
        decision_at=REFERENCE + 2 * HOUR,
        measurement_basis=MeasurementBasis.NET_EXPORT,
        source=ProductionPlanSource.COMPANY,
        source_version="v1",
        recorded_by=morning.system.member,
    )
    plans = plans_with_issue_ids(morning.plant, TOMORROW, TOMORROW, known_by=REFERENCE + 3 * HOUR)
    assert len(plans) == 1
    assert plans[0].live_issue_id == tomorrow_row.pk

    # Customer API JSON hides method version names.
    client = Client()
    client.force_login(morning.system.member)
    forecast_resp = client.get(
        f"/api/tenants/{morning.system.tenant.pk}/regions/{morning.system.region.pk}"
        f"/plants/{morning.plant.pk}/forecast/",
        {"date": TOMORROW.isoformat()},
    )
    assert forecast_resp.status_code == 200
    forecast_text = forecast_resp.content.decode()
    assert forecast_resp.json()["result"]["energy_mwh"] > 0
    for forbidden in FORBIDDEN_METHOD_STRINGS:
        assert forbidden not in forecast_text

    sites_resp = client.get(f"/api/tenants/{morning.system.tenant.pk}/sites/")
    assert sites_resp.status_code == 200
    for forbidden in FORBIDDEN_METHOD_STRINGS:
        assert forbidden not in sites_resp.content.decode()

    # Morning forecast email delivers open-blend-v4 without exposing method version names.
    email_at = REFERENCE + 20 * MINUTE
    morning.cycle(email_at)
    delivery = NotificationDelivery.objects.get(
        schedule__region_id=morning.system.region.pk, scheduled_for=email_at
    )
    assert process_notification(delivery.pk, email_at)
    message = mail.outbox[-1]
    assert isinstance(message, EmailMultiAlternatives)
    ((html, _),) = message.alternatives
    assert isinstance(html, str)
    workbook_text = str(list(attached_sheet(message).values))
    for text in (message.subject, message.body, html, workbook_text):
        for forbidden in FORBIDDEN_METHOD_STRINGS:
            assert forbidden not in text

    # Retrospective follows open-blend-v4.
    CollectionJob.objects.filter(binding=morning.system.binding).update(status="succeeded")
    retro_now = REFERENCE + 4 * HOUR
    morning.now = retro_now
    morning.plant.refresh_from_db()
    period = computable_period(morning.plant, retro_now)
    assert period is not None
    past_day = period.last
    assert past_day <= TODAY - DAY
    retro = start_retrospective(
        morning.system.admin,
        morning.system.region.pk,
        past_day,
        past_day,
        ("08:40",),
        expected_facts=morning.facts.pk,
        expected_capacity=capacity_of(morning.plant).pk,
        now=retro_now,
    )
    unit = retro.units.get()
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert unit.outcome == UnitOutcome.COMPUTED
    retro_issue = MethodIssue.objects.get(
        plant=morning.plant, origin=MethodIssueOrigin.RETROSPECTIVE, target_date=past_day
    )
    assert retro_issue.version == "open-blend-v4"
    assert retro_issue.status == MethodIssueStatus.ISSUED
    keys = set(issue_keys(morning.plant).values_list("target_date", "origin"))
    assert (TOMORROW, MethodIssueOrigin.LIVE) in keys
    assert (past_day, MethodIssueOrigin.RETROSPECTIVE) in keys

    # Outage shadow pairs and replays open-blend-v4 issue.
    configuration = morning.plant.current_configuration
    assert configuration is not None
    morning.now = REFERENCE - 2 * DAY
    OutageReferenceDecision.objects.create(
        configuration=configuration,
        source=OutageReferenceSource.SOLCAST,
        evidence=decision_evidence(configuration),
    )
    signal_day_start, _ = local_day_bounds(TODAY - 2 * DAY, configuration.timezone)
    starts = (signal_day_start + 9 * HOUR, signal_day_start + 10 * HOUR)
    sync_signals(
        morning.plant.pk,
        signals=(
            OutageSignal(
                kind="persistent_derating",
                starts_at=starts[0],
                ends_at=None,
                observed_through=starts[-1] + HOUR,
                severity=0.6,
                actual_mwh=4.0,
                expected_mwh=10.0,
                status="ongoing",
                evidence={
                    "configuration_id": configuration.pk,
                    "measurement_basis": configuration.measurement_basis,
                    "meter_identity_revision_id": None,
                    "reference_source": OutageReferenceSource.SOLCAST,
                    "meter_sources": [],
                    "comparison_intervals": [
                        [begin.isoformat(), (begin + HOUR).isoformat()] for begin in starts
                    ],
                },
                algorithm_version="trial-detector",
            ),
        ),
        evaluated_at=REFERENCE - HOUR,
        evidence_start=starts[0],
        evidence_end=REFERENCE - HOUR,
    )
    replay_at = REFERENCE + 4 * DAY
    morning.now = replay_at
    morning.meter_day(TOMORROW, 20.0)
    shadow = evaluate_outage_shadow(morning.plant, TOMORROW, TOMORROW, replay_at)
    summary = cast(dict[str, Any], shadow["summary"])
    assert summary["status"] == "paired"

    # replay_forecast_method on v4 plant: --records-known-at works; --candidate v4 alone refused.
    v4_replay = _run_replay_json(
        morning.system.admin.username,
        morning.plant.pk,
        TOMORROW.isoformat(),
        TOMORROW.isoformat(),
        "--records-known-at",
        (REFERENCE + HOUR).isoformat(),
    )
    assert v4_replay["replay_check"]["mismatches"] == []
    assert v4_replay["arms"]["a"]["version"] == "open-blend-v4"
    assert v4_replay["arms"]["b"]["version"] == "open-blend-v4"

    with pytest.raises(CommandError) as refused:
        _run_replay_json(
            morning.system.admin.username,
            morning.plant.pk,
            TOMORROW.isoformat(),
            TOMORROW.isoformat(),
            "--candidate",
            "open-blend-v4",
        )
    assert refused.value.returncode == 2
    assert (
        str(refused.value)
        == "Give --candidate or --records-known-at: the replay compares two arms."
    )

    # Part B: Mixed v2 -> v4 history plant keeps both versions readable together.
    with morning.monkeypatch.context() as setup:
        mixed_system, mixed_plant = neutral_plant(setup, label="Mixed")
        mixed_facts = enroll(
            mixed_system,
            mixed_plant,
            setup,
            at=REFERENCE - 4 * DAY,
            rows=(Row(1, HISTORY_FROM, 70.0, 92.0, arrays=TRACKING_ARRAYS),),
        )
    CollectionJob.objects.filter(binding=mixed_system.binding).update(status="succeeded")
    prev_slot = REFERENCE - 2 * DAY
    yesterday = TODAY - DAY
    morning.now = prev_slot + TICK
    prev_job = pending_slot(mixed_plant, prev_slot)
    with morning.monkeypatch.context() as legacy_v2:
        legacy_v2.setattr(issue, "choose_version", lambda _: "open-blend-v2")
        deliver_method_issue(prev_job.pk)
    v2_day_row = MethodIssue.objects.get(
        plant=mixed_plant, slot_at=prev_slot, target_date=yesterday
    )
    assert v2_day_row.version == "open-blend-v2"

    record_capacity(
        mixed_plant,
        (Row(1, HISTORY_FROM, 70.0, 92.0, arrays=fixed_arrays),),
        actor=mixed_system.admin,
        origin=CapacityOrigin.PLATFORM,
        recorded_at=REFERENCE - HOUR,
        revision=capacity_of(mixed_plant).revision + 1,
    )
    morning.now = REFERENCE + TICK
    curr_job = pending_slot(mixed_plant, REFERENCE)
    deliver_method_issue(curr_job.pk)
    v4_day_row = MethodIssue.objects.get(plant=mixed_plant, slot_at=REFERENCE, target_date=TOMORROW)
    assert v4_day_row.version == "open-blend-v4"

    mixed_issued = issued_days(mixed_plant.pk, yesterday, TOMORROW, known_by=REFERENCE + HOUR)
    assert mixed_issued[yesterday].issue.version == "open-blend-v2"
    assert mixed_issued[TOMORROW].issue.version == "open-blend-v4"
    mixed_options = issue_options(
        mixed_plant.pk, (yesterday, TOMORROW), known_by=REFERENCE + HOUR, today=TODAY
    )
    assert {yesterday, TOMORROW} <= set(mixed_options)
    mixed_da = day_ahead_issues(
        mixed_plant.pk,
        {yesterday: v2_day_row.cutoff_at, TOMORROW: v4_day_row.cutoff_at},
    )
    assert mixed_da[yesterday].pk == v2_day_row.pk
    assert mixed_da[TOMORROW].pk == v4_day_row.pk
    mixed_keys = set(issue_keys(mixed_plant).values_list("target_date", "version"))
    assert (yesterday, "open-blend-v2") in mixed_keys
    assert (TOMORROW, "open-blend-v4") in mixed_keys

    # Part C: Historical v2 tracker plant accepts --candidate open-blend-v3 replay.
    with morning.monkeypatch.context() as setup:
        v2_system, v2_plant = neutral_plant(setup, label="Tracker")
        enroll(
            v2_system,
            v2_plant,
            setup,
            at=REFERENCE - 4 * DAY,
            rows=(Row(1, HISTORY_FROM, 70.0, 92.0, arrays=TRACKING_ARRAYS),),
        )
    CollectionJob.objects.filter(binding=v2_system.binding).update(status="succeeded")
    morning.now = REFERENCE + TICK
    v2_job = pending_slot(v2_plant, REFERENCE)
    with morning.monkeypatch.context() as legacy_v2:
        legacy_v2.setattr(issue, "choose_version", lambda _: "open-blend-v2")
        deliver_method_issue(v2_job.pk)
    assert (
        MethodIssue.objects.get(plant=v2_plant, slot_at=REFERENCE, target_date=TOMORROW).version
        == "open-blend-v2"
    )
    morning.now = replay_at
    v2_vs_v3 = _run_replay_json(
        v2_system.admin.username,
        v2_plant.pk,
        TOMORROW.isoformat(),
        TOMORROW.isoformat(),
        "--candidate",
        "open-blend-v3",
    )
    assert v2_vs_v3["replay_check"]["mismatches"] == []
    assert v2_vs_v3["arms"]["a"]["version"] == "open-blend-v2"
    assert v2_vs_v3["arms"]["b"]["version"] == "open-blend-v3"
    assert mixed_facts.pk is not None

    # Replay over the mixed-version plant reports combined arm A versions.
    mixed_replay = _run_replay_json(
        mixed_system.admin.username,
        mixed_plant.pk,
        yesterday.isoformat(),
        TOMORROW.isoformat(),
        "--records-known-at",
        (REFERENCE + HOUR).isoformat(),
    )
    assert mixed_replay["arms"]["a"]["version"] == "open-blend-v2/open-blend-v4"

    # Replay before any capacity revision exists defaults arm A version to open-blend-v4,
    # and _day_output rejects a WeatherSite without a measurement basis.
    from pyracast.forecast_method.contract import DayDiagnostics, DayForecast, PlantFacts, Site
    from pyracast.method_forecasts.inputs import WeatherSite
    from pyracast.method_forecasts.replay_reads import _day_output
    from pyracast.openmeteo.access import Mode
    from pyracast.plants.models import PlantCapacity

    earliest_cap = PlantCapacity.objects.filter(plant=v2_plant).order_by("recorded_at").first()
    assert earliest_cap is not None
    before_cap = earliest_cap.recorded_at - DAY
    morning.now = before_cap
    no_cap_replay = _run_replay_json(
        v2_system.admin.username,
        v2_plant.pk,
        (before_cap - 2 * DAY).date().isoformat(),
        (before_cap - 2 * DAY).date().isoformat(),
        "--candidate",
        "open-blend-v3",
    )
    assert no_cap_replay["arms"]["a"]["version"] == "open-blend-v4"
    site_no_basis = WeatherSite(
        PlantFacts(Site(39.0, 35.0, 1000), "Europe/Istanbul", (), ()),
        morning.facts,
        capacity_of(morning.plant),
        REFERENCE,
        Mode.PAID,
        None,
    )
    with pytest.raises(ValueError, match="measurement basis"):
        _day_output(
            DayForecast(TOMORROW, "issued", (), (), DayDiagnostics({}, {}, None, 0, 0), None),
            site_no_basis,
            (),
        )


def test_open_blend_v4_readers_confidentiality_and_mixed_v2_v3_v4_spans(
    morning: Morning,
) -> None:
    from pyracast.forecast_method.contract import Member
    from pyracast.method_forecasts.gate import gate_run
    from tests.support.morning import hold_run

    versions = MappingProxyType(
        {
            "open-blend-v2": hourly_method("open-blend-v2", None, share=0.5),
            "open-blend-v3": hourly_method("open-blend-v3", None, share=0.75),
            "open-blend-v4": hourly_method("open-blend-v4", None, share=1.0),
        }
    )

    def stub_forecast(version: str, inputs: MethodInput) -> MethodOutput:
        return versions[version](inputs)

    from pyracast.method_forecasts.assemble import ZERO_HISTORY_THRESHOLDS

    morning.monkeypatch.setattr(method, "VERSIONS", versions)
    morning.monkeypatch.setattr(issue, "VERSIONS", versions)
    morning.monkeypatch.setattr(issue, "forecast", stub_forecast)
    morning.monkeypatch.setattr(issue, "HISTORY_THRESHOLDS", ZERO_HISTORY_THRESHOLDS)

    forbidden_v4 = (*FORBIDDEN_METHOD_STRINGS, "open-blend-v4", "Open Blend v4")
    fixed_arrays = _declared_fixed_arrays()
    record_capacity(
        morning.plant,
        (Row(1, HISTORY_FROM, 14.0, 16.0, arrays=fixed_arrays),),
        actor=morning.system.admin,
        origin=CapacityOrigin.PLATFORM,
        recorded_at=REFERENCE - 3 * DAY,
        revision=capacity_of(morning.plant).revision + 1,
    )
    morning.now = REFERENCE - HOUR
    morning.meter_day(TODAY - 2 * DAY, 4.0)
    morning.meter_day(TODAY - DAY, 4.5)
    morning.hold_previous()
    for member in Member:
        slot = REFERENCE - 4 * DAY
        hold_run(member, gate_run(member, slot), slot)
    morning.cycle(REFERENCE + TICK, deliver=False)
    deliver_method_issue(morning.job().pk)

    rows = list(morning.rows())
    assert [(row.target_date, row.version, row.status) for row in rows] == [
        (TODAY, "open-blend-v4", "issued"),
        (TOMORROW, "open-blend-v4", "issued"),
        (AFTER, "open-blend-v4", "issued"),
    ]
    tomorrow_row = rows[1]

    known_at = REFERENCE + TICK
    issued = issued_days(morning.plant.pk, TODAY, AFTER, known_by=known_at)
    assert set(issued) == {TODAY, TOMORROW, AFTER}
    assert all(item.issue.version == "open-blend-v4" for item in issued.values())

    options = issue_options(
        morning.plant.pk, (TODAY, TOMORROW, AFTER), known_by=known_at, today=TODAY
    )
    assert set(options) == {TODAY, TOMORROW, AFTER}
    chosen = chosen_days(morning.plant, TODAY, AFTER, now=known_at, production=lambda _: None)
    assert all(
        entry.issue is not None and entry.issue.version == "open-blend-v4"
        for entry in chosen.values()
    )

    latest_at = (
        Region.objects.filter(pk=morning.system.region.pk)
        .annotate(latest=latest_current_issue_at(OuterRef("pk")))
        .values_list("latest", flat=True)
        .get()
    )
    assert latest_at == tomorrow_row.issued_at

    day_ahead = day_ahead_issues(morning.plant.pk, {TOMORROW: tomorrow_row.cutoff_at})
    assert day_ahead[TOMORROW].pk == tomorrow_row.pk

    PlantProductionPlan.objects.create(
        plant=morning.plant,
        target_date=TOMORROW,
        decision_at=REFERENCE + 2 * HOUR,
        measurement_basis=MeasurementBasis.NET_EXPORT,
        source=ProductionPlanSource.COMPANY,
        source_version="v1",
        recorded_by=morning.system.member,
    )
    plans = plans_with_issue_ids(morning.plant, TOMORROW, TOMORROW, known_by=REFERENCE + 3 * HOUR)
    assert len(plans) == 1
    assert plans[0].live_issue_id == tomorrow_row.pk

    client = Client()
    client.force_login(morning.system.member)
    forecast_resp = client.get(
        f"/api/tenants/{morning.system.tenant.pk}/regions/{morning.system.region.pk}"
        f"/plants/{morning.plant.pk}/forecast/",
        {"date": TOMORROW.isoformat()},
    )
    assert forecast_resp.status_code == 200
    assert forecast_resp.json()["result"]["energy_mwh"] > 0
    for forbidden in forbidden_v4:
        assert forbidden not in forecast_resp.content.decode()

    sites_resp = client.get(f"/api/tenants/{morning.system.tenant.pk}/sites/")
    assert sites_resp.status_code == 200
    for forbidden in forbidden_v4:
        assert forbidden not in sites_resp.content.decode()

    email_at = REFERENCE + 20 * MINUTE
    morning.cycle(email_at)
    delivery = NotificationDelivery.objects.get(
        schedule__region_id=morning.system.region.pk, scheduled_for=email_at
    )
    assert process_notification(delivery.pk, email_at)
    message = mail.outbox[-1]
    assert isinstance(message, EmailMultiAlternatives)
    ((html, _),) = message.alternatives
    assert isinstance(html, str)
    workbook_text = str(list(attached_sheet(message).values))
    for text in (message.subject, message.body, html, workbook_text):
        for forbidden in forbidden_v4:
            assert forbidden not in text

    CollectionJob.objects.filter(binding=morning.system.binding).update(status="succeeded")
    retro_now = REFERENCE + 4 * HOUR
    morning.now = retro_now
    morning.plant.refresh_from_db()
    period = computable_period(morning.plant, retro_now)
    assert period is not None
    past_day = period.last
    retro = start_retrospective(
        morning.system.admin,
        morning.system.region.pk,
        past_day,
        past_day,
        ("08:40",),
        expected_facts=morning.facts.pk,
        expected_capacity=capacity_of(morning.plant).pk,
        now=retro_now,
    )
    unit = retro.units.get()
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert unit.outcome == UnitOutcome.COMPUTED
    retro_issue = MethodIssue.objects.get(
        plant=morning.plant, origin=MethodIssueOrigin.RETROSPECTIVE, target_date=past_day
    )
    assert retro_issue.version == "open-blend-v4"
    assert retro_issue.status == MethodIssueStatus.ISSUED

    configuration = morning.plant.current_configuration
    assert configuration is not None
    morning.now = REFERENCE - 2 * DAY
    OutageReferenceDecision.objects.create(
        configuration=configuration,
        source=OutageReferenceSource.SOLCAST,
        evidence=decision_evidence(configuration),
    )
    signal_day_start, _ = local_day_bounds(TODAY - 2 * DAY, configuration.timezone)
    starts = (signal_day_start + 9 * HOUR, signal_day_start + 10 * HOUR)
    sync_signals(
        morning.plant.pk,
        signals=(
            OutageSignal(
                kind="persistent_derating",
                starts_at=starts[0],
                ends_at=None,
                observed_through=starts[-1] + HOUR,
                severity=0.6,
                actual_mwh=4.0,
                expected_mwh=10.0,
                status="ongoing",
                evidence={
                    "configuration_id": configuration.pk,
                    "measurement_basis": configuration.measurement_basis,
                    "meter_identity_revision_id": None,
                    "reference_source": OutageReferenceSource.SOLCAST,
                    "meter_sources": [],
                    "comparison_intervals": [
                        [begin.isoformat(), (begin + HOUR).isoformat()] for begin in starts
                    ],
                },
                algorithm_version="trial-detector",
            ),
        ),
        evaluated_at=REFERENCE - HOUR,
        evidence_start=starts[0],
        evidence_end=REFERENCE - HOUR,
    )
    replay_at = REFERENCE + 4 * DAY
    morning.now = replay_at
    morning.meter_day(TOMORROW, 5.0)
    shadow = evaluate_outage_shadow(morning.plant, TOMORROW, TOMORROW, replay_at)
    assert cast(dict[str, Any], shadow["summary"])["status"] == "paired"

    # Mixed v2 / v3 / v4 recorded span: readers and replay serve and report all three versions.
    with morning.monkeypatch.context() as setup:
        mixed_system, mixed_plant = neutral_plant(setup, label="MixedV4")
        enroll(
            mixed_system,
            mixed_plant,
            setup,
            at=REFERENCE - 5 * DAY,
            rows=(Row(1, HISTORY_FROM, 70.0, 92.0, arrays=TRACKING_ARRAYS),),
        )
    CollectionJob.objects.filter(binding=mixed_system.binding).update(status="succeeded")
    day_v2, day_v3, day_v4 = TODAY - 3 * DAY, TODAY - DAY, TOMORROW
    for slot_offset, version_name in (
        (4, "open-blend-v2"),
        (2, "open-blend-v3"),
        (0, "open-blend-v4"),
    ):
        slot = REFERENCE - slot_offset * DAY
        morning.now = slot + TICK

        def _pick(_layouts: object, *, selected: str = version_name) -> str:
            return selected

        with morning.monkeypatch.context() as pin_version:
            pin_version.setattr(issue, "choose_version", _pick)
            deliver_method_issue(pending_slot(mixed_plant, slot).pk)

    v2_row = MethodIssue.objects.get(
        plant=mixed_plant, slot_at=REFERENCE - 4 * DAY, target_date=day_v2
    )
    v3_row = MethodIssue.objects.get(
        plant=mixed_plant, slot_at=REFERENCE - 2 * DAY, target_date=day_v3
    )
    v4_row = MethodIssue.objects.get(plant=mixed_plant, slot_at=REFERENCE, target_date=day_v4)
    expected_rows = ((day_v2, v2_row), (day_v3, v3_row), (day_v4, v4_row))
    assert (v2_row.version, v3_row.version, v4_row.version) == (
        "open-blend-v2",
        "open-blend-v3",
        "open-blend-v4",
    )

    mixed_issued = issued_days(mixed_plant.pk, day_v2, day_v4, known_by=REFERENCE + HOUR)
    mixed_options = issue_options(
        mixed_plant.pk, (day_v2, day_v3, day_v4), known_by=REFERENCE + HOUR, today=TODAY
    )
    da = day_ahead_issues(
        mixed_plant.pk,
        {day: expected.cutoff_at for day, expected in expected_rows},
    )
    mixed_keys = set(issue_keys(mixed_plant).values_list("pk", "target_date", "version"))
    for day, expected in expected_rows:
        assert mixed_issued[day].issue.pk == expected.pk
        assert mixed_issued[day].issue.version == expected.version
        assert [option.forecast_id for option in mixed_options[day]] == [expected.pk]
        assert da[day].pk == expected.pk
        assert da[day].version == expected.version
        assert (expected.pk, day, expected.version) in mixed_keys

    expected_mwh = {
        day_v2.isoformat(): 210.0,
        (TODAY - 2 * DAY).isoformat(): 210.0,
        day_v3.isoformat(): 315.0,
        TODAY.isoformat(): 315.0,
        day_v4.isoformat(): 420.0,
    }
    morning.now = replay_at
    records_replay = _run_replay_json(
        mixed_system.admin.username,
        mixed_plant.pk,
        day_v2.isoformat(),
        day_v4.isoformat(),
        "--records-known-at",
        (REFERENCE + HOUR).isoformat(),
    )
    assert records_replay["replay_check"] == {"recorded": 5, "equal": 5, "mismatches": []}
    assert records_replay["arms"]["a"]["version"] == "open-blend-v2/open-blend-v3/open-blend-v4"
    assert records_replay["arms"]["b"]["version"] == "open-blend-v2/open-blend-v3/open-blend-v4"
    assert {entry["day"] for entry in records_replay["days"]} == set(expected_mwh)
    for entry in records_replay["days"]:
        expected_day_mwh = expected_mwh[entry["day"]]
        assert (
            entry["a"]["score"]["variants"]["settlement_all_hours"]["forecast_mwh"]
            == expected_day_mwh
        )
        assert (
            entry["b"]["score"]["variants"]["settlement_all_hours"]["forecast_mwh"]
            == expected_day_mwh
        )

    candidate_replay = _run_replay_json(
        mixed_system.admin.username,
        mixed_plant.pk,
        day_v2.isoformat(),
        day_v4.isoformat(),
        "--candidate",
        "open-blend-v4",
    )
    assert candidate_replay["replay_check"] == {"recorded": 5, "equal": 5, "mismatches": []}
    assert candidate_replay["arms"]["a"]["version"] == "open-blend-v2/open-blend-v3/open-blend-v4"
    assert candidate_replay["arms"]["b"]["version"] == "open-blend-v4"
    assert {entry["day"] for entry in candidate_replay["days"]} == set(expected_mwh)
    for entry in candidate_replay["days"]:
        expected_day_mwh = expected_mwh[entry["day"]]
        assert (
            entry["a"]["score"]["variants"]["settlement_all_hours"]["forecast_mwh"]
            == expected_day_mwh
        )
        assert entry["b"]["score"]["variants"]["settlement_all_hours"]["forecast_mwh"] == 420.0
