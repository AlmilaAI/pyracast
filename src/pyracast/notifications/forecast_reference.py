from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, cast

from django.contrib.postgres.expressions import ArraySubquery
from django.db.models import Subquery
from django.db.models.functions import Coalesce, JSONObject

from pyracast.epias import TIMEZONE
from pyracast.incidents.evidence import decode_instant
from pyracast.local_time import local_day_bounds
from pyracast.metering.official_schedules import official_schedule_rows
from pyracast.method_forecasts.other_figure import current_outage_figure
from pyracast.notifications.models import NotificationDelivery, NotificationDeliveryStatus
from pyracast.notifications.presentation import day_from_payloads, figure, hourly_decimal_values
from pyracast.plants.capacity import in_force
from pyracast.plants.compared_hours import aggregate_decimal_intervals, decimal_interval_values
from pyracast.plants.filed_plan import active_filed_plan_confirmations
from pyracast.plants.incident_forecasts import KnownOutages, known_outages
from pyracast.plants.method_outlook import (
    MorningForecast,
    overlay_method_figure,
    provisional_record_days,
    result_to_act_on,
)
from pyracast.plants.models import Plant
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


def _mail(
    plant: Plant, day: date, now: datetime, issue_ids: Collection[int], *, today: bool
) -> Subquery:
    issue = "today_issue" if today else "method_issue"
    side = "today" if today else "tomorrow"

    slot = 0 if today else 1
    payload = f"prepared_message__report_context__days__{slot}"
    sent = NotificationDelivery.objects.filter(
        schedule__region_id=plant.region_id,
        status=NotificationDeliveryStatus.SENT,
        sent_at__lte=now,
        prepared_at__lte=now,
        transmit_started_at__lte=now,
        **{
            "region_revision": plant.region.approved_revision,
            f"{issue}_id__in": issue_ids,
            f"{payload}__date": day.isoformat(),
            f"{side}_served_minutes__isnull": False,
        },
    ).order_by("-sent_at", "-pk")
    return Subquery(
        sent.values(
            pin=JSONObject(
                at="sent_at",
                report=payload,
                issue=issue,
                version=f"{issue}_version",
                minutes=f"{side}_served_minutes",
            )
        )[:1]
    )


def _pins(
    plant: Plant, day: date, now: datetime, basis: str, issue_ids: Collection[int], *, plan: bool
) -> dict[str, Any]:
    start, end = local_day_bounds(day, plant.region.timezone)
    fields = {"ahead": _mail(plant, day, now, issue_ids, today=False)}
    if now >= start:
        fields["today"] = _mail(plant, day, now, issue_ids, today=True)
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
    return cast(dict[str, Any], Plant.objects.filter(pk=plant.pk).values(**fields).get())


def _emailed(day: date, zone: str, pin: Mapping[str, Any]) -> Reference | None:
    # The frozen report includes the losses actually applied at preparation, even
    # when the outage read failed and the email had to use the issue as stored.
    row = pin["report"]
    if row["issue_id"] != pin["issue"] or row["version_id"] != pin["version"]:
        return None
    report = day_from_payloads(
        day,
        row["normal"],
        row["outage"],
        outage_status=row["outage_status"],
        report_interval=pin["minutes"],
        timezone=zone,
    )
    values = hourly_decimal_values(report, figure(report))
    return Reference(
        "sent", decode_instant(pin["at"]), {start: value for (start, _), value in values.items()}
    )


def _morning(plant: Plant, source: MorningForecast) -> Reference | None:
    issue, version = source.issue, source.version
    if provisional_record_days(issue, version) is not None:
        return None
    known = KnownOutages(losses=())
    if source.has_incidents:
        start, end = local_day_bounds(issue.target_date, plant.region.timezone)
        known = known_outages(plant.pk, start, end, source.cutoff)
    normal, public, scenario = overlay_method_figure(
        plant,
        issue,
        60,
        source.cutoff,
        known.stops,
        version=version,
        replay=current_outage_figure,
        losses=known.losses,
    )
    ready = version.committed_at if version else public.issued_at
    return Reference("morning", ready, _hours(result_to_act_on(normal, scenario)))


def _reference(
    plant: Plant,
    day: date,
    now: datetime,
    basis: str,
    issue_ids: Collection[int],
    morning: MorningForecast | None,
    *,
    plan: bool,
) -> Reference | None:
    pins = _pins(plant, day, now, basis, issue_ids, plan=plan)
    for kind in ("confirmed", "published"):
        hours = pins.get(kind)
        if hours and len({row.get("snapshot") for row in hours}) == 1:
            return Reference(
                kind,
                decode_instant(hours[0]["at"]),
                {decode_instant(row["start"]): Decimal(str(row["energy_mwh"])) for row in hours},
            )
    mails = [pins[key] for key in ("today", "ahead") if pins.get(key)]
    try:
        if mails:
            pin = max(mails, key=lambda row: decode_instant(row["at"]))
            with decoding("method_issue", pin["issue"]):
                return _emailed(day, plant.region.timezone, pin)
        return _morning(plant, morning) if morning else None
    except DamagedStoredDataError as damage:
        log_fault("plant", plant.pk, day, "forecast_reference", damage)
        return None


def forecast_comparison(
    plant: Plant,
    day: date,
    now: datetime,
    figure: Mapping[str, Any] | None,
    issue_ids: Collection[int],
    morning: MorningForecast | None,
) -> dict[str, object]:
    regime = plant_regime(plant)
    row = in_force(regime[1], day) if regime else None
    filing = (not regime or row is not None) and files_plan(plant.region.timezone, row)
    deadline = plan_submission_deadline(day)
    config = plant.current_configuration
    reference = None
    if config and figure:
        selected = _reference(
            plant,
            day,
            now,
            config.measurement_basis,
            issue_ids,
            morning,
            plan=filing and now >= deadline,
        )
        if selected:
            reference = selected.against(figure)
    return {
        "plan_deadlines": {
            "sale": gate_window(MarketGate.SALE, day).deadline,
            "plan": deadline,
            "day_start": local_day_bounds(day, TIMEZONE.key)[0],
            "revision_minutes": 30,
        }
        if filing
        else None,
        "reference": reference,
    }
