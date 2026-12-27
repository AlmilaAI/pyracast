from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Literal

from django.urls import reverse
from django.utils.text import Truncator
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext, override

from pyracast.orchestration import waiting_steps as waiting
from pyracast.orchestration.delivery_health import HealthReport, check
from pyracast.orchestration.standing_faults import Notice

if TYPE_CHECKING:
    from django_stubs_ext import StrPromise

type HealthCategory = Literal["action", "delay", "waiting", "review"]
type HealthTone = Literal["attention", "delay", "waiting", "review", "healthy"]

CATEGORY_ORDER: tuple[HealthCategory, ...] = ("action", "delay", "waiting", "review")


@dataclass(frozen=True)
class PlantLink:
    name: str
    url: str
    note: str = ""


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
    # The first plants concerned and how many more; then they stand for the count.
    plants: tuple[PlantLink, ...] = ()
    more_plants: int = 0
    since: datetime | None = None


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
EMAILS = gettext_lazy("Review forecast emails")
OUTBOUND = gettext_lazy("Review outbound emails")
METERING = gettext_lazy("Review production collection")
MARKET = gettext_lazy("Review market collection")
IMPORTS = gettext_lazy("Review production imports")
RECOVERS = gettext_lazy("It is tried again by itself.")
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
    "forecast_version_failed": Presentation(
        gettext_lazy("Forecasts by the earlier method"),
        gettext_lazy(
            "The newest method failed, so the one before it made the forecast; the email is not "
            "affected."
        ),
        PLANTS,
        "action",
        recent=False,
    ),
    "forecast_version_broken": Presentation(
        gettext_lazy("Newest forecast method broken"),
        gettext_lazy(
            "It failed at plant after plant. The earlier method makes the forecasts until it is "
            "repaired."
        ),
        PLANTS,
        "action",
        recent=False,
    ),
    "regular_mail_not_planned": Presentation(
        gettext_lazy("Daily email not planned"),
        gettext_lazy("The daily email was due, but none was planned."),
        PLANTS,
        "action",
        recent=False,
    ),
    "full_stops_not_checked": Presentation(
        gettext_lazy("Full stops not checked"),
        gettext_lazy(
            "Production has waited more than two days for the check for full stops. Look at "
            "weather access in Settings. If that is fine, it ends by itself three days after the "
            "stop."
        ),
        PLANTS,
        "action",
        recent=False,
    ),
    "meter_days_missing": Presentation(
        gettext_lazy("No production from the meter"),
        gettext_lazy(
            "EPİAŞ has given fewer than 12 hours for each of the last three days. Look first "
            "whether EPİAŞ still publishes the plant's production, then at its market code."
        ),
        PLANTS,
        "action",
        recent=False,
    ),
    "overdue_method_jobs": Presentation(
        gettext_lazy("Delayed morning updates"),
        gettext_lazy("The morning forecast has not started."),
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
    "production_above_power": Presentation(
        gettext_lazy("Production above the plant's details"),
        gettext_lazy(
            "The plant's details do not fit its production. Above level 1.20 its forecast carries "
            "a warning; from 1.55 it gets none. Ask the workspace administrator to check them."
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
            "Past days and satellite light wait; the morning forecasts have only the public "
            "store left. Settings shows whether they have new weather. Check the payment or the "
            "key now."
        ),
        gettext_lazy("Review weather collection"),
        "action",
    ),
    "weather_history_stopped": Presentation(
        gettext_lazy("Weather access refused or collection stopped"),
        gettext_lazy(
            "Settings shows which source brought the last weather, whether the morning forecasts "
            "have it and what to do."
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
    "weather_centre_silent": Presentation(
        gettext_lazy("Weather source silent"),
        gettext_lazy(
            "One of the additional weather sources has brought nothing in time for three days. "
            "Forecasts go on without it, a little less exact."
        ),
        gettext_lazy("Review weather sources"),
        "action",
        recent=False,
    ),
    "weather_grid_cell_changed": Presentation(
        gettext_lazy("Weather grid height changed"),
        gettext_lazy(
            "The weather service reported a new height for a weather series. "
            "Open occurrences stay visible until reviewed."
        ),
        gettext_lazy("Review grid changes"),
        "review",
        recent=False,
    ),
    "open_market_incidents": Presentation(
        gettext_lazy("EPİAŞ data could not be read"),
        gettext_lazy(
            "Days of these plants are missing until EPİAŞ gives an answer that can be used."
        ),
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
    "market_refused": Presentation(
        gettext_lazy("EPİAŞ refuses our requests"),
        gettext_lazy(
            "No production or plan is read until it answers again. Check the market account."
        ),
        MARKET,
        "action",
        recent=False,
    ),
    "overdue_market_acquisitions": Presentation(
        gettext_lazy("Delayed shared meter collection"),
        gettext_lazy("The shared meter checks have not started on time."),
        MARKET,
        "delay",
    ),
    "interrupted_market_acquisitions": Presentation(
        gettext_lazy("Interrupted shared meter collection"), RECOVERS, MARKET, "action"
    ),
    "missing_market_prices": Presentation(
        gettext_lazy("Missing day-ahead prices"),
        gettext_lazy(
            "A day's final prices are missing. It is tried again by itself; check the market "
            "account."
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
        gettext_lazy("EPİAŞ data could not be read"),
        gettext_lazy(
            "EPİAŞ answered with values that could not be used, so these days are missing. Check "
            "the plant's capacity."
        ),
        METERING,
        "action",
    ),
    "overdue_notifications": Presentation(
        gettext_lazy("Delayed forecast emails"),
        gettext_lazy("Forecast emails are late."),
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
        gettext_lazy("The mail account refused the sign-in. Check its password."),
        EMAILS,
        "review",
        recent=False,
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
        gettext_lazy("Account and invitation emails are late."),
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
        gettext_lazy("Open the plant; its page says why no forecast was saved."),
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
        gettext_lazy("Production has not been read on time."),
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
        recent=False,
    ),
    "overdue_production_imports": Presentation(
        gettext_lazy("Delayed production imports"),
        gettext_lazy("A production file has waited too long to be read."),
        IMPORTS,
        "action",
    ),
    "interrupted_production_imports": Presentation(
        gettext_lazy("Interrupted production imports"), RECOVERS, IMPORTS, "action"
    ),
    "failed_production_imports": Presentation(
        gettext_lazy("Failed production imports"),
        gettext_lazy("A production file could not be read in the last 24 hours. Open the plant."),
        IMPORTS,
        "review",
        recent=False,
    ),
    "overdue_forecast_updates": Presentation(
        gettext_lazy("Delayed forecast updates"),
        gettext_lazy("A forecast update after an outage or capacity change is late."),
        PLANTS,
        "action",
    ),
    "failed_forecast_updates": Presentation(
        gettext_lazy("Failed forecast updates"),
        gettext_lazy(
            "The forecast of a coming day lacks an outage or capacity change. It is tried again "
            "every hour."
        ),
        PLANTS,
        "action",
        recent=False,
    ),
}


def action_url(key: str) -> str:
    scope = check(key).scope
    if scope.startswith("market_"):
        return reverse("admin:workspace_market_collection")
    if scope == "grid":
        return reverse("admin:workspace_weather_grid")
    if scope == "weather":
        return f"{reverse('admin:workspace_settings')}?issue={key}#weather-history"
    if scope == "weather_centres":
        return f"{reverse('admin:workspace_settings')}#weather-history"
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


def presented_with_silent(key: str, seen: int, silent: int) -> HealthCheck:
    found = presented(key, seen + silent)
    if not silent:
        return found
    if seen:
        note = _("At plants that nobody outside Pyracast sees: %(count)s.") % {"count": silent}
        return replace(found, help=f"{found.help} {note}")
    note = _(
        "Only at plants that nobody outside Pyracast sees, so no alarm email was sent. "
        "Look when you have time."
    )
    advice = "" if key == waiting.CHECK_KEY else f" {found.help}"
    return replace(found, category="review", recent=False, help=f"{note}{advice}")


@dataclass(frozen=True)
class Machinery:
    """A fault of the system itself, with its place on the operations page."""

    label: StrPromise
    help: StrPromise
    section: Literal["dispatch", "queues"]
    category: HealthCategory = "action"


MACHINERY: Mapping[str, Machinery] = {
    "restore_hold": Machinery(
        gettext_lazy("Background work held after a restore"),
        gettext_lazy(
            "Nothing the restored database held open is sent and no scheduled work runs "
            "until the hold is lifted."
        ),
        "dispatch",
    ),
    "broker": Machinery(
        gettext_lazy("Message broker not answering"),
        gettext_lazy("Forecast and email work has stopped."),
        "queues",
    ),
    "unconsumed_queues": Machinery(
        gettext_lazy("Message queues without a worker"),
        gettext_lazy("Forecast or email work is waiting and nothing picks it up."),
        "queues",
    ),
    "missing_queues": Machinery(
        gettext_lazy("Missing message queues"),
        gettext_lazy("Forecast or email work is not picked up."),
        "queues",
    ),
    "dispatch": Machinery(
        gettext_lazy("Dispatcher phases needing attention"),
        gettext_lazy("Scheduled work has stopped running."),
        "dispatch",
    ),
    "dead_letters": Machinery(
        gettext_lazy("Work that ended with an unexpected error"),
        gettext_lazy("The queue does not try it again. The entries disappear after a week."),
        "queues",
        "review",
    ),
    "heavy_statement": Machinery(
        gettext_lazy("One query takes most of the database's time"),
        gettext_lazy("Pages and forecasts may be slow."),
        "dispatch",
        "review",
    ),
}
_SECTION_LINKS = {
    "dispatch": gettext_lazy("Review dispatcher"),
    "queues": gettext_lazy("Review queues"),
}


def _machinery_checks(report: HealthReport) -> list[HealthCheck]:
    phases = [str(state.phase.label) for state in report.phases if not state.healthy]
    counts = {
        "restore_hold": int(report.restore_hold is not None),
        "broker": int(report.broker_unreachable),
        "unconsumed_queues": len(report.unconsumed_queues),
        "missing_queues": len(report.missing_queues),
        "dispatch": len(phases),
        "dead_letters": report.dead_letters,
        "heavy_statement": int(report.heavy_statement is not None),
    }
    return [
        HealthCheck(
            key=key,
            label=str(found.label),
            count=counts[key],
            help=f"{found.help} ({', '.join(phases)})" if key == "dispatch" else str(found.help),
            action_url=f"{reverse('admin:workspace_operations')}#{found.section}-title",
            action_label=str(_SECTION_LINKS[found.section]),
            category=found.category,
            recent=False,
        )
        for key, found in MACHINERY.items()
        if counts[key]
    ]


def notice_texts(notice: Notice) -> tuple[str, str]:
    """What the operator's mail says: the faults, and what each means. They pass through the cloud
    log, so they name no plant or company."""
    with override("tr"):
        titles, advice = [], []
        for key, plants in notice.faults.items():
            fault = PRESENTATION.get(key) or MACHINERY[key]
            titles.append(
                ngettext("%(fault)s (%(count)s plant)", "%(fault)s (%(count)s plants)", plants)
                % {"fault": fault.label, "count": plants}
                if plants
                else str(fault.label)
            )
            advice.append(f"{fault.label}: {fault.help}")
    # The limits of a mail's subject and of a label in the cloud log.
    return Truncator("; ".join(titles)).chars(200), Truncator(" ".join(advice)).chars(1000)


def summarize_health(report: HealthReport) -> HealthSummary:
    checks = [
        *_machinery_checks(report),
        *(
            presented_with_silent(key, seen, silent)
            for key in PRESENTATION
            if (seen := report.counts[key]) + (silent := report.silent_counts.get(key, 0))
        ),
    ]
    rows = [replace(row, since=report.since.get(row.key)) for row in _one_market_row(checks)]
    return titled(rows, report.checked_at)


# One fault, two sources: a shared feed's incident and a plant's own refused answer. The row
# that stays is the incident's, whose page can check again.
MARKET_UNREAD = ("open_market_incidents", "market_response_changed")


def _one_market_row(checks: list[HealthCheck]) -> list[HealthCheck]:
    found = {item.key: item for item in checks if item.key in MARKET_UNREAD}
    if len(found) < 2:
        return checks
    incidents, own = (found[key] for key in MARKET_UNREAD)
    # The more severe one speaks, so that a customer's fault keeps its words and its link.
    worse = min(incidents, own, key=lambda item: CATEGORY_ORDER.index(item.category))
    # The same fault is counted by both, so the larger count stands.
    shown = replace(worse, key=incidents.key, count=max(incidents.count, own.count))
    return [shown if item is incidents else item for item in checks if item is not own]


def titled(checks: list[HealthCheck], checked_at: datetime) -> HealthSummary:
    ordered = tuple(sorted(checks, key=lambda item: CATEGORY_ORDER.index(item.category)))
    categories = {item.category for item in ordered}
    if "action" in categories:
        return HealthSummary(_("Action needed"), "attention", ordered, checked_at)
    if "delay" in categories:
        return HealthSummary(_("Work is late"), "delay", ordered, checked_at)
    if "waiting" in categories:
        return HealthSummary(_("Work is waiting for you"), "waiting", ordered, checked_at)
    if "review" in categories:
        return HealthSummary(_("Outcomes need review"), "review", ordered, checked_at)
    return HealthSummary(_("Healthy"), "healthy", (), checked_at)
