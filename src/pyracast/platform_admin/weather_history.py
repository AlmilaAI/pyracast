from dataclasses import dataclass
from datetime import datetime

from django.contrib.messages import get_messages
from django.contrib.messages.storage.base import Message
from django.http import HttpRequest
from django.utils import timezone
from django.utils.formats import date_format, number_format
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext

from pyracast.method_forecasts.weather_extension_preview import (
    WeatherEstimate,
    sign_extension_preview,
)
from pyracast.method_forecasts.weather_history_progress import (
    ACCESS_REFUSED,
    InternalWeatherEstimate,
    SetAsideSpan,
    WeatherHistoryProgress,
    earlier_progress,
    history_budget,
    initial_requests,
    weather_history_progress,
)
from pyracast.plants.approval import Declarations
from pyracast.plants.models import Plant
from pyracast.platform_admin.health import WEATHER_HISTORY_NO_DATA_HELP
from pyracast.regions.models import RegionLocationChangeRequest
from pyracast.weather_centres.reads import source_states
from pyracast.weather_centres.runs import Source

HISTORY_ANCHOR = "weather-history"
PAID_WEATHER_ANCHOR = "paid-weather"
STOP_REASONS = {
    "provider_authentication_failed": gettext_lazy("Weather credential rejected"),
    "provider_quota_exceeded": gettext_lazy("Weather account quota reached"),
    "admission_paused": gettext_lazy("Weather requests are paused for credential rotation."),
    "stale_credential_generation": gettext_lazy("Weather credential needs verification"),
    ACCESS_REFUSED: gettext_lazy("The weather service refused access"),
    "provider_unavailable": gettext_lazy("The weather service is not responding"),
    "request_refused": gettext_lazy("The weather service refused the requests"),
    "unreadable_response": gettext_lazy("The response could not be read"),
    "provider_run_empty": gettext_lazy("The weather service returned no data"),
    "processing_failed": gettext_lazy("Weather history could not be processed"),
}
SOURCES = {
    Source.ENSEMBLE: gettext_lazy("ECMWF ensemble"),
    Source.MET_OFFICE: gettext_lazy("Met Office global model"),
    Source.CLOUD_LAYERS: gettext_lazy("ECMWF cloud layers"),
    Source.ICON: gettext_lazy("German ICON model"),
    Source.WEATHERNEXT: gettext_lazy("Google WeatherNext 3 mean"),
}
STATES = {
    "queued": gettext_lazy("Scheduled for weather collection"),
    "loading": gettext_lazy("Collecting"),
    "waiting": gettext_lazy("Waiting for production data"),
    "entry_limit": gettext_lazy("Initial limit reached"),
    "ready": gettext_lazy("Ready"),
    "partial": gettext_lazy("Partial data"),
    "not_needed": gettext_lazy("Not needed"),
}
PREPARATION_TONES = {
    "stopped": "attention",
    "entry_limit": "review",
    "repair_limit": "review",
    "month_limit": "review",
}


def weather_history_notices(request: HttpRequest) -> dict[str, list[Message]]:
    all_messages = list(get_messages(request))
    return {
        "weather_history_notices": [
            message for message in all_messages if message.extra_tags == HISTORY_ANCHOR
        ],
        "paid_weather_notices": [
            message for message in all_messages if message.extra_tags == PAID_WEATHER_ANCHOR
        ],
    }


def collected_sources() -> list[dict[str, object]]:
    return [{"name": SOURCES[state.source], "state": state} for state in source_states()]


def stopped_reason(reason: str) -> str:
    return _("Stopped: %(reason)s") % {"reason": STOP_REASONS[reason]}


def preparation_label(progress: WeatherHistoryProgress) -> str:
    if progress.state == "stopped":
        return stopped_reason(progress.stop_reason)
    if progress.available_at is not None:
        if progress.state == "month_limit":
            return _("Monthly limit reached · Resumes %(date)s") % {
                "date": date_format(progress.available_at, "j M Y")
            }
        if progress.state == "repair_limit":
            return _("Monthly repair limit reached · Resumes %(date)s") % {
                "date": date_format(progress.available_at, "j M Y")
            }
        at = timezone.localtime(progress.available_at)
        return _("Next attempt: %(when)s") % {"when": date_format(at, "j M Y, H:i")}
    return str(STATES[progress.state])


def set_aside_rows(spans: list[SetAsideSpan]) -> list[dict[str, object]]:
    return [
        {
            "item": span.item,
            "reason": STOP_REASONS[span.stop],
            "wait": preparation_label(span.wait),
        }
        for span in spans
    ]


NO_WEATHER_HERE = gettext_lazy(
    "We hold no weather data for this location. Use the location of a registered plant."
)
ALREADY_COLLECTED = gettext_lazy(
    "Weather collection is already active at the requested location (0 additional calls)."
)


@dataclass(frozen=True)
class ApprovalEstimate:
    notice: str = ""
    limit: str = ""
    token: str = ""


def approval_estimate(shown: Declarations, now: datetime) -> ApprovalEstimate | None:
    """What an approval confirms; a sentence only when weather data would refuse or delay it."""
    estimate = initial_requests(shown, now)
    if not estimate:
        return None
    if isinstance(estimate, InternalWeatherEstimate):
        return ApprovalEstimate(limit="" if estimate.active else str(NO_WEATHER_HERE))
    if not estimate.available:
        return ApprovalEstimate(
            limit=_(
                "Weather needs cannot be estimated, so approval is refused. "
                "Check the weather account in Settings."
            )
        )
    return ApprovalEstimate(
        limit=_loading_limit(estimate, now), token=sign_extension_preview(estimate)
    )


def _loading_limit(estimate: WeatherEstimate, now: datetime) -> str:
    calls = estimate.calls
    if estimate.active or not calls:
        return ""
    if estimate.notice:
        return _("Weather requests are stopped (%(reason)s): clear this in Settings.") % {
            "reason": STOP_REASONS[estimate.notice]
        }
    budget = history_budget(now)
    later = _("Approve as usual: past weather still missing loads from %(date)s.") % {
        "date": date_format(budget.resets_at, "j M Y")
    }
    if not budget.remaining:
        return later
    if calls + estimate.spent > budget.calls_per_point_entry:
        return _(
            "Past weather stops at %(limit)s calls per location: raise that limit in Settings "
            "to load all of it."
        ) % {"limit": number_format(budget.calls_per_point_entry, force_grouping=True)}
    return later if calls > budget.remaining else ""


def _extension_notice(estimate: WeatherEstimate) -> str:
    parts = []
    if estimate.additional:
        parts.append(
            _(
                "Earlier weather history needs %(calls)s additional calls "
                "(%(admissible)s within limits)."
            )
            % {"calls": estimate.additional, "admissible": estimate.admissible}
        )
    if estimate.unverified:
        parts.append(_("Earlier history is waiting for archive verification."))
    if estimate.held:
        parts.append(_("Some earlier days are on hold."))
    return " ".join(parts)


def move_estimate(
    shown: Declarations, change: RegionLocationChangeRequest, now: datetime
) -> ApprovalEstimate:
    estimate = initial_requests(shown, now, move=change)
    if isinstance(estimate, InternalWeatherEstimate):
        return ApprovalEstimate(str(ALREADY_COLLECTED if estimate.active else NO_WEATHER_HERE))
    if estimate and not estimate.available:
        return ApprovalEstimate(_("Estimate unavailable"))
    notice = ""
    if estimate:
        notice = _extension_notice(estimate)
        if not estimate.active:
            notice = (
                _(
                    "Approval after the move opens weather collection here with "
                    "about %(calls)s initial calls."
                )
                % {"calls": estimate.calls}
                + " "
                + notice
            ).strip()
        elif not notice:
            notice = str(ALREADY_COLLECTED)
    return ApprovalEstimate(notice, token=sign_extension_preview(estimate))


def preparation_detail(progress: WeatherHistoryProgress) -> str:
    parts = []
    if progress.total:
        parts.append(
            _("%(ready)s of %(total)s records ready")
            % {
                "ready": number_format(progress.ready, force_grouping=True),
                "total": number_format(progress.total, force_grouping=True),
            }
        )
    return " · ".join(parts)


def _recheck_detail(count: int) -> str:
    if not count:
        return ""
    return ngettext(
        "%(count)s record awaiting recheck",
        "%(count)s records awaiting recheck",
        count,
    ) % {"count": number_format(count, force_grouping=True)}


def preparation_context(plant: Plant | None, now: datetime) -> dict[str, object]:
    progress = weather_history_progress(plant, now)
    details = (
        preparation_detail(progress),
        _recheck_detail(progress.awaiting_recheck),
        str(WEATHER_HISTORY_NO_DATA_HELP) if progress.tripped else "",
    )
    return {
        "weather_progress": progress,
        "earlier_weather": earlier_progress(plant, now),
        "weather_progress_label": preparation_label(progress),
        "weather_progress_tone": PREPARATION_TONES.get(progress.state, ""),
        "weather_progress_details": tuple(detail for detail in details if detail),
        "weather_attention": progress.state in PREPARATION_TONES or progress.tripped,
    }
