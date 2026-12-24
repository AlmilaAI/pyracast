from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Literal

from django.urls import reverse
from django.utils.text import format_lazy
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from pyracast.notifications.send_window import REGULAR_SEND_TIME
from pyracast.orchestration import waiting_steps as waiting
from pyracast.orchestration.delivery_health import HealthReport, check

if TYPE_CHECKING:
    from django_stubs_ext import StrPromise

type HealthCategory = Literal["action", "delay", "waiting", "review"]
type HealthTone = Literal["attention", "delay", "waiting", "review", "healthy"]

CATEGORY_ORDER: tuple[HealthCategory, ...] = ("action", "delay", "waiting", "review")


@dataclass(frozen=True)
class HealthCheck:
    key: str
    label: str
    count: int
    help: str
    action_url: str
    action_label: str
    category: HealthCategory
    recent: bool = True


@dataclass(frozen=True)
class HealthSummary:
    title: str
    tone: HealthTone
    checks: tuple[HealthCheck, ...]
    checked_at: datetime


@dataclass(frozen=True)
class Presentation:
    label: StrPromise
    help: StrPromise
    action_label: StrPromise
    category: HealthCategory
    recent: bool = True


PLANTS = gettext_lazy("Review affected plants")
CONNECTIONS = gettext_lazy("Review provider connections")
COLLECTIONS = gettext_lazy("Review collections")
EMAILS = gettext_lazy("Review forecast emails")
OUTBOUND = gettext_lazy("Review outbound emails")
METERING = gettext_lazy("Review production collection")
MARKET = gettext_lazy("Review market collection")
CALIBRATIONS = gettext_lazy("Review calibrations")
IMPORTS = gettext_lazy("Review production imports")
RECOVERS = gettext_lazy("Check the dispatcher and worker; the dispatcher recovers expired leases.")
WEATHER_HISTORY_NO_DATA_HELP = gettext_lazy(
    "At least 20 requests yielded no weather data. Check the point in Settings."
)

PRESENTATION: Mapping[str, Presentation] = {
    "outreach_mailbox_refused": Presentation(
        gettext_lazy("Mailbox for company emails refused"),
        gettext_lazy(
            "Google refused the mailbox that sends your emails to companies. Connect it again; "
            "the daily forecast email is not affected."
        ),
        gettext_lazy("Review the sender"),
        "action",
        recent=False,
    ),
    waiting.CHECK_KEY: Presentation(
        gettext_lazy("Steps waiting for you"),
        gettext_lazy("Customers see an incomplete or paused result until you act."),
        PLANTS,
        "waiting",
    ),
    "invalid_reminder_recipients": Presentation(
        gettext_lazy("Invalid forecast email recipients"),
        gettext_lazy("Ask the workspace administrator to correct the saved recipient addresses."),
        PLANTS,
        "action",
    ),
    "meter_identity_contradictions": Presentation(
        gettext_lazy("Meter settlement ID contradiction"),
        gettext_lazy(
            "EPİAŞ reported a different settlement ID for a connected plant. "
            "Settlement collection is paused until you verify both identities."
        ),
        PLANTS,
        "action",
    ),
    "tomorrow_missing": Presentation(
        gettext_lazy("Missing forecasts"),
        gettext_lazy(
            "The morning update has not saved the next day's forecast 20 minutes after its time."
        ),
        PLANTS,
        "action",
    ),
    "forecasts_stopped": Presentation(
        gettext_lazy("Forecasts stopped after a change"),
        gettext_lazy(
            "The plant had forecasts, but none since its location or meter point changed. "
            "The list says what is missing."
        ),
        PLANTS,
        "action",
        recent=False,
    ),
    "regular_mail_not_planned": Presentation(
        gettext_lazy("Daily email not planned"),
        format_lazy(
            gettext_lazy(
                "The daily email was due at {time}, but none was planned. Look first at the "
                "dispatcher's log on the server."
            ),
            time=REGULAR_SEND_TIME.strftime("%H:%M"),
        ),
        PLANTS,
        "action",
        recent=False,
    ),
    "full_stops_not_checked": Presentation(
        gettext_lazy("Full stops not checked"),
        gettext_lazy(
            "Production has waited more than two days for the check for full stops. Look first "
            "at weather access in Settings, then at the worker's log on the server. If both are "
            "fine, the satellites gave no light for a stop; the alarm then ends by itself three "
            "days after that stop."
        ),
        PLANTS,
        "action",
        recent=False,
    ),
    "meter_days_missing": Presentation(
        gettext_lazy("No production from the meter"),
        gettext_lazy(
            "EPİAŞ has given no complete day for at least three days. Look first whether EPİAŞ "
            "still publishes the plant's production, then at its market code."
        ),
        PLANTS,
        "action",
        recent=False,
    ),
    "overdue_method_jobs": Presentation(
        gettext_lazy("Delayed morning updates"),
        gettext_lazy(
            "The morning forecast has not started. Look at the dispatcher and worker services "
            "on the server."
        ),
        PLANTS,
        "action",
    ),
    "interrupted_method_jobs": Presentation(
        gettext_lazy("Interrupted morning updates"), RECOVERS, PLANTS, "action"
    ),
    "failed_method_jobs": Presentation(
        gettext_lazy("Failed morning updates"),
        gettext_lazy("The list gives the reason."),
        PLANTS,
        "action",
    ),
    "plants_not_forecast_yet": Presentation(
        gettext_lazy("Plants not forecast yet"),
        gettext_lazy(
            "The plant's layout, limit or equipment is not forecast yet, or it is still "
            "gathering initial history. Open the plant to review it."
        ),
        PLANTS,
        "review",
        recent=False,
    ),
    "morning_weather_late": Presentation(
        gettext_lazy("Morning weather data late"),
        gettext_lazy("Some weather data was late on at least 3 mornings in the last 14 days."),
        PLANTS,
        "review",
        recent=False,
    ),
    "weather_unreadable": Presentation(
        gettext_lazy("Weather data unreadable"),
        gettext_lazy("The weather service sent data that could not be read."),
        PLANTS,
        "review",
        recent=False,
    ),
    "weather_without_access": Presentation(
        gettext_lazy("Paid and free weather access refused"),
        gettext_lazy(
            "Only the morning forecasts can still get new weather; past days and satellite light "
            "wait. Check the payment or the key now."
        ),
        gettext_lazy("Review weather collection"),
        "action",
    ),
    "weather_history_stopped": Presentation(
        gettext_lazy("Weather access refused or collection stopped"),
        gettext_lazy(
            "Settings shows the reason. While the paid access is refused, weather comes from the "
            "free access and forecasts go on. Check the payment or the key; the paid access "
            "returns by itself once the service accepts the same key. Confirm a changed key or "
            "any other incident in Settings."
        ),
        gettext_lazy("Review weather collection"),
        "action",
    ),
    "weather_history_no_data": Presentation(
        gettext_lazy("Weather collection requests returned no data"),
        WEATHER_HISTORY_NO_DATA_HELP,
        gettext_lazy("Review weather collection"),
        "action",
        recent=False,
    ),
    "weather_history_load_limit": Presentation(
        gettext_lazy("Weather collection at point limit"),
        gettext_lazy("Open Settings to review the point entry or monthly repair limit."),
        gettext_lazy("Review weather collection"),
        "review",
        recent=False,
    ),
    "weather_grid_cell_changed": Presentation(
        gettext_lazy("Weather grid cell or height changed"),
        gettext_lazy(
            "The weather service changed the grid cell or reported height for a weather series. "
            "Open occurrences stay visible until reviewed."
        ),
        gettext_lazy("Review grid changes"),
        "review",
        recent=False,
    ),
    "unvalidated_provider_credentials": Presentation(
        gettext_lazy("Provider keys awaiting validation"),
        gettext_lazy("Validate the current private key before collections resume."),
        CONNECTIONS,
        "action",
    ),
    "blocked_provider_credentials": Presentation(
        gettext_lazy("Provider keys needing attention"),
        gettext_lazy("Review the provider key and validate the connection after correcting it."),
        CONNECTIONS,
        "action",
    ),
    "open_market_incidents": Presentation(
        gettext_lazy("Open market collection incidents"),
        gettext_lazy("One or more shared meter feeds have an unresolved provider failure."),
        MARKET,
        "action",
        recent=False,
    ),
    "paused_market_incidents": Presentation(
        gettext_lazy("Incidents on stopped feeds"),
        gettext_lazy("Checks resume when collection reopens."),
        MARKET,
        "review",
        recent=False,
    ),
    "overdue_market_acquisitions": Presentation(
        gettext_lazy("Delayed shared meter collection"),
        gettext_lazy(
            "Shared meter checks have not started on time. Check the dispatcher and worker."
        ),
        MARKET,
        "delay",
    ),
    "interrupted_market_acquisitions": Presentation(
        gettext_lazy("Interrupted shared meter collection"), RECOVERS, MARKET, "action"
    ),
    "missing_market_prices": Presentation(
        gettext_lazy("Missing day-ahead prices"),
        gettext_lazy(
            "A day's final prices are missing. Collection retries by itself; "
            "check the market account and the worker."
        ),
        MARKET,
        "action",
        recent=False,
    ),
    "official_schedule_incidents": Presentation(
        gettext_lazy("Official schedule collection incidents"),
        gettext_lazy(
            "Official catalogue or unit schedule collection hit an unresolved "
            "provider, revision, or schema error. Review affected scopes in Operations."
        ),
        gettext_lazy("Review official schedule incidents"),
        "action",
    ),
    "stopped_official_schedule_incidents": Presentation(
        gettext_lazy("Open incidents on stopped official units"),
        gettext_lazy(
            "These units were stopped after all subscribers left. "
            "Their open incidents remain recorded and alarm again immediately if reopened."
        ),
        gettext_lazy("Review stopped official units"),
        "review",
    ),
    "official_schedule_capacity_refused": Presentation(
        gettext_lazy("Official plans rejected by plant capacity"),
        gettext_lazy(
            "The official plan exceeded ten times the plant's registered power ceiling, "
            "so no plan was saved for this plant. Check the plant's capacity or mapping."
        ),
        gettext_lazy("Review affected plants"),
        "action",
    ),
    "market_response_changed": Presentation(
        gettext_lazy("Market response changed"),
        gettext_lazy(
            "EPİAŞ answered in a form or with values this plant cannot use, so its values "
            "were not updated. Run the market response check on the host and check the "
            "plant's capacity."
        ),
        METERING,
        "action",
    ),
    "weather_key_refused": Presentation(
        gettext_lazy("Weather data key refused"),
        gettext_lazy(
            "The free access did not help either, so forecasts use the weather data already "
            "stored. Check the payment or the key; access opens by itself once the service "
            "accepts the same key. Confirm a changed key in Settings."
        ),
        PLANTS,
        "action",
    ),
    "regions_without_recent_forecasts": Presentation(
        gettext_lazy("Plants without recent forecasts"),
        gettext_lazy("Check the connection, daily quota and recent collections."),
        PLANTS,
        "action",
    ),
    "provider_cooldowns": Presentation(
        gettext_lazy("Provider request delays"),
        gettext_lazy(
            "Requests resume automatically after the provider delay. Preserve the shared quota."
        ),
        CONNECTIONS,
        "delay",
    ),
    "overdue_collections": Presentation(
        gettext_lazy("Delayed collections"),
        gettext_lazy("Check the collection dispatcher and worker."),
        COLLECTIONS,
        "action",
    ),
    "interrupted_collections": Presentation(
        gettext_lazy("Interrupted collections"), RECOVERS, COLLECTIONS, "action"
    ),
    "failed_collections": Presentation(
        gettext_lazy("Failed collections"),
        gettext_lazy(
            "Review the recorded error and the plant connection before changing settings."
        ),
        COLLECTIONS,
        "review",
    ),
    "overdue_notifications": Presentation(
        gettext_lazy("Delayed forecast emails"),
        gettext_lazy("Forecast emails are late. Look at the notifications service on the server."),
        EMAILS,
        "action",
    ),
    "interrupted_notifications": Presentation(
        gettext_lazy("Interrupted forecast emails"),
        gettext_lazy(
            "Review the outcome; uncertain transmission must not be resent automatically."
        ),
        EMAILS,
        "action",
    ),
    "failed_notifications": Presentation(
        gettext_lazy("Forecast email outcomes needing review"),
        gettext_lazy(
            "Review failed, unavailable or unknown outcomes. "
            "Reconcile unknown acceptance before resending."
        ),
        EMAILS,
        "review",
    ),
    "missed_notifications": Presentation(
        gettext_lazy("Missed forecast email send times"),
        gettext_lazy("Check notification worker availability and the delivery deadline."),
        EMAILS,
        "review",
    ),
    "mail_authentication_failures": Presentation(
        gettext_lazy("Email authentication failures"),
        gettext_lazy(
            "Review the recorded failure and ask the deployment operator to check mail credentials."
        ),
        EMAILS,
        "review",
    ),
    "paused_notifications": Presentation(
        gettext_lazy("Paused forecast email send times"),
        gettext_lazy(
            "A plant's recipient list is over the limit, empty or holds an invalid address. "
            "Ask the workspace administrator to correct it."
        ),
        EMAILS,
        "review",
    ),
    "overdue_outbound_mail": Presentation(
        gettext_lazy("Delayed account and invitation emails"),
        gettext_lazy("Check the notification worker and the dispatcher."),
        OUTBOUND,
        "action",
    ),
    "failed_outbound_mail": Presentation(
        gettext_lazy("Failed account and invitation emails"),
        gettext_lazy(
            "Review the recorded error. The person can request an account email again. The "
            "workspace administrator can send an invitation again; while the workspace has "
            "none, Pyracast sends it."
        ),
        OUTBOUND,
        "review",
    ),
    "uncertain_outbound_mail": Presentation(
        gettext_lazy("Account and invitation emails with an unknown outcome"),
        gettext_lazy(
            "They may have arrived and are never resent. The person can request an account "
            "email again. The workspace administrator can send an invitation again; while the "
            "workspace has none, Pyracast sends it."
        ),
        OUTBOUND,
        "review",
    ),
    "unavailable_forecasts": Presentation(
        gettext_lazy("Forecast emails prepared without saved forecasts"),
        gettext_lazy("Review the plant collection history and approved connection."),
        EMAILS,
        "review",
    ),
    "partial_forecasts": Presentation(
        gettext_lazy("Forecast emails prepared with partial forecasts"),
        gettext_lazy("Review saved forecast coverage; missing intervals are not zero."),
        EMAILS,
        "review",
    ),
    "unchecked_outage_notifications": Presentation(
        gettext_lazy("Forecast emails sent without checking outages"),
        gettext_lazy(
            "The outage records could not be read, and nobody has read them since. Restore "
            "access or repair the damaged record; the check then runs by itself."
        ),
        EMAILS,
        "action",
    ),
    "overdue_metering": Presentation(
        gettext_lazy("Delayed production collection"),
        gettext_lazy("Check the production dispatcher and worker."),
        METERING,
        "action",
    ),
    "interrupted_metering": Presentation(
        gettext_lazy("Interrupted production collection"), RECOVERS, METERING, "action"
    ),
    "failed_metering": Presentation(
        gettext_lazy("Failed production collection"),
        gettext_lazy(
            "Review the recorded error, target period and reported-production connection."
        ),
        METERING,
        "review",
    ),
    "overdue_calibrations": Presentation(
        gettext_lazy("Delayed calibrations"),
        gettext_lazy("Check the calibration worker and the dispatcher."),
        CALIBRATIONS,
        "action",
    ),
    "interrupted_calibrations": Presentation(
        gettext_lazy("Interrupted calibrations"), RECOVERS, CALIBRATIONS, "action"
    ),
    "failed_calibrations": Presentation(
        gettext_lazy("Failed calibrations"),
        gettext_lazy("Review the recorded error before requesting the calibration again."),
        CALIBRATIONS,
        "review",
    ),
    "overdue_production_imports": Presentation(
        gettext_lazy("Delayed production imports"),
        gettext_lazy(
            "A production file import has not started after the background wait. "
            "Check the dispatcher and worker."
        ),
        IMPORTS,
        "action",
    ),
    "interrupted_production_imports": Presentation(
        gettext_lazy("Interrupted production imports"), RECOVERS, IMPORTS, "action"
    ),
    "failed_production_imports": Presentation(
        gettext_lazy("Failed production imports"),
        gettext_lazy(
            "A production file import stopped in the last 24 hours after exhausting "
            "its attempts. Review the plant and worker logs."
        ),
        IMPORTS,
        "review",
        recent=False,
    ),
    "delayed_shadow_updates": Presentation(
        gettext_lazy("Delayed shadow updates"),
        gettext_lazy(
            "A scheduled shadow update is missing or unfinished 60 minutes after its time. "
            "Customers are not affected."
        ),
        PLANTS,
        "delay",
    ),
    "overdue_forecast_updates": Presentation(
        gettext_lazy("Delayed forecast updates"),
        gettext_lazy(
            "A forecast update after an outage or capacity change has waited past "
            "its target time. Check the dispatcher and worker."
        ),
        PLANTS,
        "action",
    ),
    "failed_forecast_updates": Presentation(
        gettext_lazy("Failed forecast updates"),
        gettext_lazy(
            "The forecast of a coming day lacks an outage or capacity change. "
            "The update is tried again every hour; check the worker's logs."
        ),
        PLANTS,
        "action",
        recent=False,
    ),
}


def action_url(key: str) -> str:
    scope = check(key).scope
    if scope in ("market_acquisitions", "market_incidents", "market_prices"):
        return reverse("admin:workspace_market_collection")
    if scope == "grid":
        return reverse("admin:workspace_weather_grid")
    if scope == "weather":
        return f"{reverse('admin:workspace_settings')}?issue={key}#weather-history"
    if scope in ("plants", "sites"):
        return f"{reverse('admin:workspace_plants')}?issue={key}"
    if key == "uncertain_outbound_mail":
        return f"{reverse('admin:notifications_outboundmail_changelist')}?status__exact=uncertain"
    if scope == "outreach":
        return reverse("admin:workspace_email_sender")
    if scope == "mail":
        return reverse("admin:notifications_outboundmail_changelist")
    return f"{reverse('admin:workspace_operations')}?issue={key}#{scope}-title"


def presented(key: str, count: int) -> HealthCheck:
    presentation = PRESENTATION[key]
    return HealthCheck(
        key=key,
        label=str(presentation.label),
        count=count,
        help=str(presentation.help),
        action_url=action_url(key),
        action_label=str(presentation.action_label),
        category=presentation.category,
        recent=presentation.recent,
    )


def queue_check(key: str, label: str, help_text: str, queues: list[str]) -> HealthCheck:
    services = sorted({"notifications" if name == "notifications" else "worker" for name in queues})
    return HealthCheck(
        key=key,
        label=label,
        count=len(queues),
        help=help_text % {"queues": ", ".join(queues), "services": ", ".join(services)},
        action_url=f"{reverse('admin:workspace_operations')}#queues-title",
        action_label=_("Review queues"),
        category="action",
    )


def summarize_health(report: HealthReport) -> HealthSummary:
    checks = [presented(key, report.counts[key]) for key in PRESENTATION if report.counts[key] > 0]
    unhealthy_phases = [state for state in report.phases if not state.healthy]
    if unhealthy_phases:
        checks.insert(
            0,
            HealthCheck(
                key="dispatch",
                label=_("Dispatcher phases needing attention"),
                count=len(unhealthy_phases),
                help=_("Check the dispatcher process and its last successful run: %(phases)s.")
                % {"phases": ", ".join(str(state.phase.label) for state in unhealthy_phases)},
                action_url=f"{reverse('admin:workspace_operations')}#dispatch-title",
                action_label=_("Review dispatcher"),
                category="action",
            ),
        )
    if missing := report.missing_queues:
        checks.insert(
            0,
            queue_check(
                "missing_queues",
                _("Missing message queues"),
                _(
                    "Work is not picked up because these queues are missing: %(queues)s. "
                    "Look at this service on the server: %(services)s."
                ),
                missing,
            ),
        )
    if unconsumed := report.unconsumed_queues:
        checks.insert(
            0,
            queue_check(
                "unconsumed_queues",
                _("Message queues without a worker"),
                _(
                    "Work waits in these queues and nothing picks it up: %(queues)s. "
                    "Look at this service on the server: %(services)s."
                ),
                unconsumed,
            ),
        )
    if report.broker_unreachable:
        checks.insert(
            0,
            HealthCheck(
                key="broker",
                label=_("Message broker not answering"),
                count=1,
                help=_(
                    "Forecast and email work has stopped. Look at the rabbitmq service "
                    "on the server."
                ),
                action_url=f"{reverse('admin:workspace_operations')}#queues-title",
                action_label=_("Review queues"),
                category="action",
            ),
        )
    if report.restore_hold is not None:
        checks.insert(
            0,
            HealthCheck(
                key="restore_hold",
                label=_("Background work held after a restore"),
                count=1,
                help=_(
                    "Nothing the restored database held open is sent and no scheduled work runs "
                    "until the operator lifts the hold on the server."
                ),
                action_url=f"{reverse('admin:workspace_operations')}#dispatch-title",
                action_label=_("Review dispatcher"),
                category="action",
            ),
        )
    checks.sort(key=lambda item: CATEGORY_ORDER.index(item.category))
    categories = {item.category for item in checks}
    if "action" in categories:
        return HealthSummary(_("Action needed"), "attention", tuple(checks), report.checked_at)
    delays = {item.key for item in checks if item.category == "delay"}
    if delays:
        title = _("Provider delay") if delays == {"provider_cooldowns"} else _("Work is late")
        return HealthSummary(title, "delay", tuple(checks), report.checked_at)
    if "waiting" in categories:
        title = _("Work is waiting for you")
        return HealthSummary(title, "waiting", tuple(checks), report.checked_at)
    if "review" in categories:
        return HealthSummary(_("Outcomes need review"), "review", tuple(checks), report.checked_at)
    return HealthSummary(_("Healthy"), "healthy", (), report.checked_at)
