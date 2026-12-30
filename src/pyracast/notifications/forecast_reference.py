from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

from django.contrib.postgres.expressions import ArraySubquery
from django.db.models import Subquery, Value
from django.db.models.functions import Coalesce, JSONObject

from pyracast.epias import TIMEZONE
from pyracast.incidents.evidence import (
    IncidentEvidence,
    decode_instant,
    decode_scenario_incident,
    relevant_revisions,
)
from pyracast.incidents.models import IncidentRevision
from pyracast.local_time import local_day_bounds
from pyracast.metering.official_schedules import official_schedule_rows
from pyracast.method_forecasts.market_clock import PLAN_UPDATE_LEAD, morning_cutoff, morning_issues
from pyracast.method_forecasts.other_figure import current_outage_figure
from pyracast.notifications.models import NotificationDelivery, NotificationDeliveryStatus
from pyracast.plants.capacity import in_force
from pyracast.plants.compared_hours import aggregate_decimal_intervals, decimal_interval_values
from pyracast.plants.filed_plan import active_filed_plan_confirmations
from pyracast.plants.issued_forecasts import overlay_annotations
from pyracast.plants.method_outlook import (
    overlay_method_figure,
    provisional_record_days,
    result_to_act_on,
)
from pyracast.plants.models import MethodIssue, MethodIssueVersion, Plant
from pyracast.plants.plan_source import (
    MarketGate,
    files_plan,
    gate_window,
    plan_submission_deadline,
)
from pyracast.plants.regime import plant_regime
from pyracast.stored_data import DamagedStoredDataError, decoding, log_fault


@dataclass(frozen=True)
class Reference:
    kind: str
    at: datetime
    hours: Mapping[datetime, Decimal | None]

    def against(self, figure: Mapping[str, Any]) -> dict[str, object]:
        current = _hours(figure)
        rows = []
        for start in sorted(self.hours.keys() | current.keys()):
            prior = self.hours.get(start)
            latest = current.get(start)
            rows.append(
                {
                    "start": start,
                    "energy_mwh": prior,
                    "delta_mwh": latest - prior
                    if latest is not None and prior is not None
                    else None,
                }
            )
        return {"kind": self.kind, "at": self.at, "hours": rows}


def _hours(figure: Mapping[str, Any]) -> dict[datetime, Decimal | None]:
    minutes = figure["resolution_minutes"]
    intervals = decimal_interval_values(figure["intervals"], resolution_minutes=minutes) or {}
    hourly = aggregate_decimal_intervals(intervals, minutes, 60)
    return {start: energy for (start, _), energy in hourly.items()}


def _mail(plant: Plant, day: date, now: datetime, basis: str, *, today: bool) -> Subquery:
    issue = "today_issue" if today else "method_issue"
    side = "today" if today else "tomorrow"

    sent = NotificationDelivery.objects.filter(
        schedule__region_id=plant.region_id,
        region_revision=cast(int, plant.region.approved_revision),
        status=NotificationDeliveryStatus.SENT,
        sent_at__lte=now,
        transmit_started_at__lte=now,
        **{
            f"{issue}__plant_id": plant.pk,
            f"{issue}__target_date": day,
            f"{issue}__configuration__measurement_basis": basis,
            f"{side}_served_minutes__isnull": False,
            f"{side}_overlay_revision_ids__isnull": False,
        },
    ).order_by("-sent_at", "-pk")
    return Subquery(
        sent.values(
            pin=JSONObject(
                at="sent_at",
                issue=issue,
                version=f"{issue}_version",
                minutes=f"{side}_served_minutes",
                overlays=f"{side}_overlay_revision_ids",
            )
        )[:1]
    )


def _pins(plant: Plant, day: date, now: datetime, basis: str, *, plan: bool) -> dict[str, Any]:
    start, end = local_day_bounds(day, plant.region.timezone)
    cutoff = min(now, morning_cutoff(day))
    morning = morning_issues(plant.pk, day, cutoff).values(
        pin=JSONObject(
            issue="pk",
            version="morning_version_id",
            minutes=Value(60),
        )
    )
    fields = {"morning": Subquery(morning[:1])}
    if plant.region.approved_revision is not None:
        fields["ahead"] = _mail(plant, day, now, basis, today=False)
        if now >= start:
            fields["today"] = _mail(plant, day, now, basis, today=True)
    if plan:
        confirmed = (
            active_filed_plan_confirmations(plant, day, day, known_by=now)
            .filter(measurement_basis=basis)
            .order_by("hours__starts_at")
        )
        fields["confirmed"] = ArraySubquery(
            confirmed.values(
                row=JSONObject(
                    start="hours__starts_at",
                    energy_mwh="hours__energy_mwh",
                    at=Coalesce("declared_filed_at", "recorded_at"),
                )
            )
        )
        if now >= start:
            published = official_schedule_rows(plant, start, end, known_by=now).filter(
                active_basis=basis, matches_meter=True
            )
            fields["published"] = ArraySubquery(
                published.values(
                    row=JSONObject(
                        start="interval_start",
                        energy_mwh="planned_mwh",
                        at="snapshot__retrieved_at",
                        snapshot="snapshot_id",
                    )
                )
            )
    # Choose the day once. Only the winning forecast needs payloads, steps and outage evidence.
    return cast(dict[str, Any], Plant.objects.filter(pk=plant.pk).values(**fields).get())


def _forecast(plant: Plant, day: date, now: datetime, pin: Mapping[str, Any]) -> Reference | None:
    start, end = local_day_bounds(day, plant.region.timezone)
    sent = "overlays" in pin
    at = decode_instant(pin["at"]) if sent else min(now, morning_cutoff(day))
    revisions = (
        IncidentRevision.objects.filter(incident__plant_id=plant.pk, pk__in=pin["overlays"])
        if sent
        else relevant_revisions(plant.pk, start, at)
    )
    annotations = {
        **overlay_annotations(),
        "records": ArraySubquery(
            revisions.order_by("incident_id").values(
                row=JSONObject(
                    incident_id="incident_id",
                    revision_id="pk",
                    revision="revision",
                    recorded_at="created_at",
                    snapshot="snapshot",
                )
            )
        ),
    }
    issues = MethodIssue.objects.customer_visible().filter(
        plant=plant, pk=pin["issue"], target_date=day, issued_at__lte=at
    )
    fields = ("plant_id", "target_date", "issued_at", "slot_at", "version", "configuration")
    figure = ("payloads", "steps", "diagnostics", "capacity_id")
    version = None
    if pin["version"] is not None:
        version = (
            MethodIssueVersion.objects.filter(
                plant=plant, issue__in=issues, pk=pin["version"], committed_at__lte=at
            )
            .select_related("issue__configuration")
            .only(
                *(f"issue__{field}" for field in fields),
                *figure,
                "committed_at",
                "incident_revision_ids",
            )
            .annotate(**annotations)
            .first()
        )
        if version is None:
            return None
        issue = version.issue
    else:
        source = (
            issues.select_related("configuration")
            .only(*fields, *figure)
            .annotate(**annotations)
            .first()
        )
        if source is None:
            return None
        issue = source
    if provisional_record_days(issue, version) is not None:
        return None
    records = vars(version or issue)["records"] or []
    if sent and len(records) != len(pin["overlays"]):
        return None
    stops: list[IncidentEvidence] = []
    losses: list[IncidentEvidence] = []
    for row in records:
        outage = decode_scenario_incident({**row["snapshot"], **row})
        if outage.cancelled_at is None and outage.overlaps(start, end):
            (stops if outage.stops_plant or outage.effect_unknown else losses).append(outage)
    normal, public, scenario = overlay_method_figure(
        plant,
        issue,
        pin["minutes"],
        at,
        tuple(stops),
        version=version,
        replay=None if sent else current_outage_figure,
        losses=None if sent else tuple(losses),
    )
    result = result_to_act_on(normal, scenario)
    if result["resolution_minutes"] != pin["minutes"]:
        return None
    ready = version.committed_at if version else public.issued_at
    return Reference("sent" if sent else "morning", at if sent else ready, _hours(result))


def _reference(
    plant: Plant, day: date, now: datetime, basis: str, *, plan: bool
) -> Reference | None:
    pins = _pins(plant, day, now, basis, plan=plan)
    for kind in ("confirmed", "published"):
        hours = pins.get(kind)
        if hours and len({row.get("snapshot") for row in hours}) == 1:
            return Reference(
                kind,
                decode_instant(hours[0]["at"]),
                {decode_instant(row["start"]): Decimal(str(row["energy_mwh"])) for row in hours},
            )
    mails = [pins[key] for key in ("today", "ahead") if pins.get(key)]
    pin = max(mails, key=lambda row: decode_instant(row["at"]), default=pins["morning"])
    if not pin:
        return None
    try:
        with decoding("method_issue", pin["issue"]):
            return _forecast(plant, day, now, pin)
    except DamagedStoredDataError as damage:
        log_fault("plant", plant.pk, day, "forecast_reference", damage)
        return None


def forecast_comparison(
    plant: Plant, day: date, now: datetime, figure: Mapping[str, Any] | None
) -> dict[str, object]:
    regime = plant_regime(plant)
    row = in_force(regime[1], day) if regime else None
    filing = (not regime or row is not None) and files_plan(plant.region.timezone, row)
    deadline = plan_submission_deadline(day)
    config = plant.current_configuration
    reference = None
    if config and figure:
        selected = _reference(
            plant, day, now, config.measurement_basis, plan=filing and now >= deadline
        )
        if selected:
            reference = selected.against(figure)
    return {
        "plan_deadlines": {
            "sale": gate_window(MarketGate.SALE, day).deadline,
            "plan": deadline,
            "day_start": local_day_bounds(day, TIMEZONE.key)[0],
            "revision_minutes": PLAN_UPDATE_LEAD // timedelta(minutes=1),
        }
        if filing
        else None,
        "reference": reference,
    }
