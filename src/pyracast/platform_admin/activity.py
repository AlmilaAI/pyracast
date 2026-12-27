from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from pyracast.plants.events import DisconnectCause
from pyracast.plants.models import (
    PlantConfiguration,
    PlantEvent,
    PlantEventAction,
    RegimeEvidenceKind,
    active_plant,
)
from pyracast.platform_admin.member_labels import member_label
from pyracast.regions.models import AuditAction, AuditEvent, active_region


@dataclass(frozen=True, slots=True)
class ActivityRow:
    label: str
    created_at: datetime
    who: str = ""
    detail: str = ""


RETIRED_CONFIGURATION_FIELD_LABELS = {
    "inverter_capacity_mw": gettext_lazy("Inverter capacity (MW AC)"),
    "mounting_type": gettext_lazy("Mounting"),
}


def _plant_event_detail(action: str, details: Mapping[str, Any]) -> str:
    if action == PlantEventAction.CONFIGURATION_CREATED:
        names: dict[str, Any] = {
            **RETIRED_CONFIGURATION_FIELD_LABELS,
            **{
                field.name: field.verbose_name for field in PlantConfiguration._meta.concrete_fields
            },
        }
        return ", ".join(str(names.get(name, name)) for name in details.get("changed_fields") or ())
    if action == PlantEventAction.EPIAS_DISCONNECTED and (cause := details.get("cause")):
        return str(DisconnectCause(cause).label)
    if action in (
        PlantEventAction.SUBMISSION_SAVED,
        PlantEventAction.PLANT_CODE_PROPOSED,
    ) and details.get("eic_confirmed_as_registered"):
        return _("Code confirmed as registered")
    if action == PlantEventAction.REGIME_EVIDENCE_RECORDED and (kind := details.get("kind")):
        label = str(RegimeEvidenceKind(kind).label)
        reference = details.get("reference") or ""
        return f"{label}: {reference}" if reference else label
    return ""


def _plant_activity(region_id: int, limit: int) -> list[tuple[datetime, str, int, ActivityRow]]:
    rows = (
        PlantEvent.objects.filter(active_plant("plant__"), plant__region_id=region_id)
        .select_related("actor")
        .order_by("-created_at", "-pk")[:limit]
    )
    return [
        (
            event.created_at,
            "plant",
            event.pk,
            ActivityRow(
                str(PlantEventAction(event.action).label),
                event.created_at,
                member_label(event.actor) if event.actor is not None else _("Automatic"),
                detail=_plant_event_detail(event.action, event.details),
            ),
        )
        for event in rows
    ]


def _audit_label(action: str) -> str:
    """After a way back the trail may hold an action that only a later version names."""
    return str(AuditAction(action).label) if action in AuditAction else action


def recent_activity_context(region_id: int, *, limit: int = 5) -> list[ActivityRow]:
    """A live plant's audit and plant events merged, newest first."""
    events = AuditEvent.objects.filter(active_region("region__"))
    audit = [
        (
            event.created_at,
            "audit",
            event.pk,
            ActivityRow(
                _audit_label(event.action),
                event.created_at,
                member_label(event.actor) or _("Automatic"),
            ),
        )
        for event in events.filter(region_id=region_id)
        .select_related("actor")
        .order_by("-created_at", "-pk")[:limit]
    ]
    merged = sorted(
        [*audit, *_plant_activity(region_id, limit)], key=lambda row: row[:3], reverse=True
    )
    return [entry[3] for entry in merged[:limit]]
