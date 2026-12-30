"""What was deleted for good, by whom and at whose request. A record names nothing by a foreign
key, so it outlives the plant, the workspace and their audit trail."""

import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import date
from enum import StrEnum

from django.contrib.admin.models import DELETION, LogEntry
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.db.models import QuerySet

from pyracast.accounts.audit import SecurityEvent, record_security_event
from pyracast.accounts.models import Tenant
from pyracast.plants.models import Plant


class Deleted(StrEnum):
    PLANT = "plant"
    WORKSPACE = "workspace"
    ESTIMATES = "estimates"
    LIVE_FORECASTS = "live_forecasts"


class Counted(StrEnum):
    PLANTS = "plants"
    MEMBERS = "members"
    LIVE_DAYS = "live_days"
    ESTIMATE_DAYS = "estimate_days"
    PRODUCTION_VALUES = "production_values"
    FILES = "files"
    OUTAGES = "outages"
    FORECAST_EMAILS = "forecast_emails"


@dataclass(frozen=True)
class LiveScore:
    """What deleted live forecasts added to our own score, so deleting them never improves it."""

    days: int
    hours: int
    absolute_error_mwh: float
    output_mwh: float


@dataclass(frozen=True, kw_only=True)
class Deletion:
    """`object_id` and `name` are the workspace's for a workspace, else the plant's. `first_day`
    and `last_day` bound the forecast days. `live_score` is null without live forecasts or when
    they could not be scored."""

    kind: Deleted
    tenant_id: int
    workspace: str
    object_id: int
    name: str
    asked_by: str = ""
    counts: Mapping[Counted, int] = field(default_factory=dict)
    first_day: date | None = None
    last_day: date | None = None
    live_score: LiveScore | None = None
    # A deleted workspace that wanted no calls; its call record goes with it.
    do_not_call: bool = False


_HEAD = '{"deleted": '


def record_deletion(actor: User, deletion: Deletion) -> LogEntry:
    """Call it in the transaction that makes the deletion final."""
    values = asdict(deletion)
    kept = {
        "deleted": values.pop("kind"),
        **{key: values[key] for key in values if key not in ("object_id", "name")},
    }
    entry: LogEntry = LogEntry.objects.create(
        user=actor,
        content_type=ContentType.objects.get_for_model(
            Tenant if deletion.kind is Deleted.WORKSPACE else Plant
        ),
        object_id=str(deletion.object_id),
        object_repr=deletion.name,
        action_flag=DELETION,
        change_message=json.dumps(kept, ensure_ascii=False, default=date.isoformat),
    )
    record_security_event(
        SecurityEvent.DATA_DELETED,
        user_id=actor.pk,
        tenant_id=deletion.tenant_id,
        target_id=deletion.object_id,
        reason=deletion.kind.value,
        count=sum(deletion.counts.values()),
    )
    return entry


def deletion_records() -> QuerySet[LogEntry]:
    return (
        LogEntry.objects.filter(action_flag=DELETION, change_message__startswith=_HEAD)
        .select_related("user")
        .order_by("-action_time", "-pk")
    )


def _day(value: str | None) -> date | None:
    return None if value is None else date.fromisoformat(value)


def deletion_of(entry: LogEntry) -> Deletion:
    kept = json.loads(entry.change_message)
    score = kept["live_score"]
    return Deletion(
        kind=Deleted(kept["deleted"]),
        tenant_id=kept["tenant_id"],
        workspace=kept["workspace"],
        object_id=int(entry.object_id or 0),
        name=entry.object_repr,
        asked_by=kept["asked_by"],
        counts={Counted(key): count for key, count in kept["counts"].items()},
        first_day=_day(kept["first_day"]),
        last_day=_day(kept["last_day"]),
        live_score=None if score is None else LiveScore(**score),
        do_not_call=kept.get("do_not_call", False),
    )
