from decimal import Decimal
from typing import Any

from django import template
from django.utils.formats import localize
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

register = template.Library()

MOUNT_LABELS = {
    "fixed": gettext_lazy("Fixed"),
    "single_axis": gettext_lazy("Single-axis tracker"),
    "dual_axis": gettext_lazy("Dual-axis tracker"),
    "other": gettext_lazy("Other"),
}


@register.filter
def capacity_number(value: float | Decimal | None) -> str:
    if value is None:
        return str(_("Not known"))
    number = Decimal(str(value))
    cleaned = Decimal("0") if number == 0 else number.normalize()
    return str(localize(cleaned))


@register.filter
def layout_summary(row: Any) -> str:
    arrays = getattr(row, "arrays", ())
    if not arrays:
        return "—"
    if len(arrays) == 1:
        array = arrays[0]
        mount = getattr(array, "mount", "")
        if mount == "other":
            description = getattr(array, "other_description", "")
            base = f"{_('Other')}: {description}" if description else str(_("Other"))
        else:
            base = str(MOUNT_LABELS.get(mount, mount))
    else:
        base = str(_("%(count)s arrays") % {"count": len(arrays)})
    parts = [base]
    storage = getattr(row, "storage", None)
    if storage is not None and getattr(storage, "present", None) is True:
        parts.append(str(_("Storage")))
    other_gen = getattr(row, "other_generation", None)
    if other_gen is not None and getattr(other_gen, "present", None) is True:
        parts.append(str(_("Other generation")))
    return " · ".join(parts)
