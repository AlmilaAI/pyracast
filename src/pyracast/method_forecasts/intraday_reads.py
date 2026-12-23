from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from typing import cast

from pyracast.plants.issued_forecasts import issue_at_current_basis
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    Plant,
    PlantConfiguration,
)
from pyracast.update_clock import morning_of

from .as_issued_reads import _scored_hours, counted_figure, span_truth
from .intraday_scores import IntradayAccuracyReport, ShadowPairEvidence, score_intraday_pairs
from .version_comparison import ERROR_COMPARISON


def _config_key(configuration: PlantConfiguration) -> tuple[str, float, float, str]:
    return (
        configuration.measurement_basis,
        configuration.latitude,
        configuration.longitude,
        configuration.timezone,
    )


def intraday_accuracy_report(
    plant: Plant,
    first: date,
    last: date,
    now: datetime,
    *,
    lead_minutes: int = 60,
    tolerance_percent: Decimal | None = None,
) -> IntradayAccuracyReport:
    """Call inside `read_snapshot()`; reads committed shadow/morning pairs and EPİAŞ meters."""
    truth = span_truth(plant, first, last, now)
    base_shadow = MethodIssue.objects.filter(
        plant=plant,
        origin=MethodIssueOrigin.SHADOW,
        status=MethodIssueStatus.ISSUED,
        mode="paid",
        target_date__range=(first, last),
    ).exclude(diagnostics__has_key=ERROR_COMPARISON)
    total_shadow_in_span = base_shadow.count()
    shadow_issues = list(
        base_shadow.filter(issue_at_current_basis())
        .select_related("configuration")
        .order_by("target_date", "slot_at", "issued_at", "pk")
    )
    excluded_other_basis = total_shadow_in_span - len(shadow_issues)
    morning_refs = {morning_of(row.reference_at) for row in shadow_issues}
    target_dates = {row.target_date for row in shadow_issues}
    candidates: defaultdict[tuple[datetime, date, str], list[MethodIssue]] = defaultdict(list)
    if shadow_issues:
        for row in (
            MethodIssue.objects.filter(
                issue_at_current_basis(),
                plant=plant,
                origin=MethodIssueOrigin.LIVE,
                status=MethodIssueStatus.ISSUED,
                mode="paid",
                reference_at__in=morning_refs,
                target_date__in=target_dates,
            )
            .select_related("configuration")
            .order_by("-slot_at", "-issued_at", "-pk")
        ):
            candidates[(row.reference_at, row.target_date, row.version)].append(row)

    evidence: list[ShadowPairEvidence] = []
    excluded_without_baseline = 0
    for shadow in shadow_issues:
        shadow_cfg = cast(PlantConfiguration, shadow.configuration)
        expected_cfg = _config_key(shadow_cfg)
        baseline = next(
            (
                live
                for live in candidates[
                    (morning_of(shadow.reference_at), shadow.target_date, shadow.version)
                ]
                if live.issued_at <= shadow.slot_at
                and _config_key(cast(PlantConfiguration, live.configuration)) == expected_cfg
            ),
            None,
        )
        if baseline is None:
            excluded_without_baseline += 1
            continue
        hours = _scored_hours(shadow.target_date, shadow_cfg)
        evidence.append(
            ShadowPairEvidence(
                target_date=shadow.target_date,
                slot_at=shadow.slot_at,
                reference_at=shadow.reference_at,
                shadow_issued_at=shadow.issued_at,
                morning_issue_id=baseline.pk,
                shadow_issue_id=shadow.pk,
                changed_meter_evidence=(
                    shadow.inputs.get("meter_sha256") != baseline.inputs.get("meter_sha256")
                ),
                scored_hours=hours,
                outage_hours=truth.outage_hours(hours),
                curtailed_hours=truth.curtailed_hours(hours),
                false_zero_hours=truth.false_zero_hours(hours),
                morning_forecast=counted_figure(baseline, context="intraday_accuracy"),
                shadow_forecast=counted_figure(shadow, context="intraday_accuracy"),
                provisional=truth.meters.provisional,
                settlement=truth.meters.settlement,
            )
        )
    basis = (
        plant.current_configuration.measurement_basis
        if plant.current_configuration is not None
        else None
    )
    return score_intraday_pairs(
        plant_id=plant.pk,
        first_day=first,
        last_day=last,
        measurement_basis=basis,
        read_at=now,
        evidence=evidence,
        lead_minutes=lead_minutes,
        tolerance_percent=tolerance_percent,
        shadow_issues_in_span=total_shadow_in_span,
        excluded_without_morning_baseline=excluded_without_baseline,
        excluded_other_basis=excluded_other_basis,
    )
