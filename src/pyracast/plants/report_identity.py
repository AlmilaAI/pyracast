import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.utils.translation import gettext as _

_SUBJECT_NAME_LIMIT = 28
_MARKET_TIMEZONE = "Europe/Istanbul"
_YEAR_PROBES = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 7, 1, tzinfo=UTC))
_UNSAFE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069\ud800-\udfff\ufffe\uffff]"
)
_TURKISH = str.maketrans("\u0131\u0130şŞğĞüÜöÖçÇ", "iIsSgGuUoOcC")


def safe_text(value: str) -> str:
    return _UNSAFE.sub(lambda m: " " if m[0].isspace() else "", value)


def clean_label(value: str, *, fallback: str = "") -> str:
    return " ".join(safe_text(value).split()) or fallback


def truncate_label(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[: limit - 1].rstrip() + "…"


@dataclass(frozen=True)
class ReportIdentity:
    tenant_id: int
    workspace_name: str
    region_id: int
    plant_name: str

    @property
    def plant_label(self) -> str:
        return clean_label(self.plant_name, fallback=_("Plant"))

    @property
    def workspace_label(self) -> str:
        return clean_label(self.workspace_name, fallback=_("Workspace"))


def mail_plant_name(name: str, *, short: bool = False) -> str:
    label = clean_label(name, fallback=_("Plant"))
    return truncate_label(label, _SUBJECT_NAME_LIMIT) if short else label


@dataclass(frozen=True)
class MailIdentity(ReportIdentity):
    show_plant_id: bool

    def mail_plant(self, *, short: bool = False) -> str:
        label = mail_plant_name(self.plant_name, short=short)
        return f"{label} (#{self.region_id})" if self.show_plant_id else label

    def mail_workspace(self, *, short: bool = False) -> str:
        label = clean_label(self.workspace_name, fallback=_("Workspace"))
        return truncate_label(label, _SUBJECT_NAME_LIMIT) if short else label


def workbook_heading(identity: ReportIdentity, suffix: str = "") -> str:
    id_tag = (
        f" (#{identity.region_id})"
        if isinstance(identity, MailIdentity) and identity.show_plant_id
        else ""
    )
    if not suffix:
        return f"{identity.plant_label}{id_tag} · {identity.workspace_label}"
    room = (160 - len(suffix) - len(f"{id_tag} · ")) // 2
    plant = truncate_label(identity.plant_label, room) + id_tag
    workspace = truncate_label(identity.workspace_label, room)
    return f"{plant} · {workspace}{suffix}"


def _zone_offset_label(zone: ZoneInfo, at: datetime) -> str:
    local = at.astimezone(zone)
    total_minutes = round((local.replace(tzinfo=UTC) - local.astimezone(UTC)).total_seconds() / 60)
    if total_minutes == 0:
        return "UTC"
    sign = "-" if total_minutes < 0 else "+"
    hours, minutes = divmod(abs(total_minutes), 60)
    return f"UTC{sign}{hours}:{minutes:02d}" if minutes else f"UTC{sign}{hours}"


def time_zone_label(
    tz_name: str, *, start_date: date | None = None, end_date: date | None = None
) -> str:
    if tz_name == _MARKET_TIMEZONE:
        return _("Türkiye time (UTC+3)")
    zone = ZoneInfo(tz_name)
    labels: list[str] = []
    if start_date is not None and end_date is not None:
        for offset_days in range((end_date - start_date).days + 1):
            current = start_date + timedelta(days=offset_days)
            for wall in (time(0, 0), time(23, 59)):
                label = _zone_offset_label(zone, datetime.combine(current, wall, tzinfo=zone))
                if label not in labels:
                    labels.append(label)
    else:
        for probe in _YEAR_PROBES:
            label = _zone_offset_label(zone, probe)
            if label not in labels:
                labels.append(label)
    return " / ".join(labels)


def slug_part(value: str, *, fallback: str) -> str:
    # The shared filename format removes CRLF pairs before normalizing single-line labels.
    label = clean_label(value.replace("\r\n", ""))
    label = unicodedata.normalize("NFC", label).translate(_TURKISH).lower()
    letters = "".join(
        ch
        for ch in unicodedata.normalize("NFKD", label)
        if not unicodedata.category(ch).startswith("M")
    )
    return re.sub("[^a-z0-9]+", "-", letters).strip("-")[:24].rstrip("-") or fallback


def export_stem(identity: ReportIdentity) -> str:
    workspace = slug_part(identity.workspace_name, fallback="workspace")
    plant = slug_part(identity.plant_name, fallback="plant")
    return f"pyracast-w{identity.tenant_id}-{workspace}-p{identity.region_id}-{plant}"


def mail_export_stem(identity: MailIdentity) -> str:
    plant = slug_part(identity.plant_name, fallback="plant")
    return f"{plant}-{identity.region_id}" if identity.show_plant_id else plant
