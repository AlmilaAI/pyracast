import re
import unicodedata
from dataclasses import dataclass

from django.utils.translation import gettext as _

_SUBJECT_NAME_LIMIT = 28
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


def named_with_id(
    name: str, resource_id: int, *, fallback: str, max_chars: int | None = None
) -> str:
    label = clean_label(name, fallback=fallback)
    if max_chars is not None:
        label = truncate_label(label, max_chars)
    return f"{label} (#{resource_id})"


@dataclass(frozen=True)
class ReportIdentity:
    tenant_id: int
    workspace_name: str
    region_id: int
    plant_name: str

    @property
    def plant_label(self) -> str:
        return named_with_id(self.plant_name, self.region_id, fallback=_("Plant"))

    @property
    def workspace_label(self) -> str:
        return named_with_id(self.workspace_name, self.tenant_id, fallback=_("Workspace"))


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
    if isinstance(identity, MailIdentity):
        if not suffix:
            return f"{identity.mail_plant()} · {identity.mail_workspace()}"
        id_tag = f" (#{identity.region_id})" if identity.show_plant_id else ""
        room = (160 - len(suffix) - len(f"{id_tag} · ")) // 2
        plant = truncate_label(clean_label(identity.plant_name, fallback=_("Plant")), room) + id_tag
        workspace = truncate_label(
            clean_label(identity.workspace_name, fallback=_("Workspace")), room
        )
        return f"{plant} · {workspace}{suffix}"
    if not suffix:
        return f"{identity.plant_label} · {identity.workspace_label}"
    room = (160 - len(suffix) - len(f" (#{identity.region_id}) ·  (#{identity.tenant_id})")) // 2
    plant = named_with_id(
        identity.plant_name, identity.region_id, fallback=_("Plant"), max_chars=room
    )
    workspace = named_with_id(
        identity.workspace_name, identity.tenant_id, fallback=_("Workspace"), max_chars=room
    )
    return f"{plant} · {workspace}{suffix}"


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


def limit_label(kind: str) -> str:
    return _("Grid export limit") if kind == "export_limit" else _("Inverter capacity")
