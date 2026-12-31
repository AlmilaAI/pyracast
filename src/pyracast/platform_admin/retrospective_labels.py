from datetime import timedelta

from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext

from pyracast.background.retry_policy import RETROSPECTIVE_UNIT

DAY_TAKES = timedelta(seconds=30)
REASONS = {
    "too_few_members": gettext_lazy("Too little weather data"),
    "missing_hours": gettext_lazy("Some hours could not be calculated"),
    "short_meter_history": gettext_lazy("Production history too short"),
    "short_analog_history": gettext_lazy("Too few similar past days"),
    "facts_incomplete": gettext_lazy("Plant details missing"),
    "no_configuration": gettext_lazy("No technical details"),
    "unsupported_mounting": gettext_lazy("Mounting type not supported"),
    "undeclared_array_direction": gettext_lazy("Array direction not declared"),
    "unsupported_export_limit": gettext_lazy("Export limit not supported"),
    "missing_inverter_capacity": gettext_lazy("Inverter capacity not known"),
    "unsupported_site_equipment": gettext_lazy("Storage or other generation on site not supported"),
    "delivery_protected": gettext_lazy("Used by a forecast email"),
    "superseded_inputs": gettext_lazy("Plant records changed"),
    "invalid_evidence": gettext_lazy("Stored outage records invalid"),
    "method_error": gettext_lazy("Calculation error"),
    "deleted": gettext_lazy("Model forecasts deleted"),
    "live_deleted": gettext_lazy("Live forecasts deleted"),
}


def duration_label(minutes: int) -> str:
    hours, rest = divmod(minutes, 60)
    if not hours:
        return ngettext("%(count)s minute", "%(count)s minutes", rest) % {"count": rest}
    hours_label = ngettext("%(count)s hour", "%(count)s hours", hours) % {"count": hours}
    if not rest:
        return hours_label
    rest_label = ngettext("%(count)s minute", "%(count)s minutes", rest) % {"count": rest}
    return _("%(hours)s %(minutes)s") % {"hours": hours_label, "minutes": rest_label}


def reason_label(code: str) -> str:
    if code == "attempts_exhausted":
        count = RETROSPECTIVE_UNIT.max_attempts
        return ngettext("Failed after %(count)s try", "Failed after %(count)s tries", count) % {
            "count": count
        }
    return str(REASONS[code])
