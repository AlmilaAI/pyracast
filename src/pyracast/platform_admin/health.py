from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Literal

from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.text import Truncator
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext, override

from pyracast.market_rules.dollar_rates import DOLLAR_RATE_UNREAD
from pyracast.orchestration import waiting_steps as waiting
from pyracast.orchestration.delivery_health import Check, HealthReport, Scope, check
from pyracast.orchestration.standing_faults import Notice
from pyracast.weather_centres.country_runs import OLDER_WEATHER_UNREAD
from pyracast.weather_centres.runs import Source

if TYPE_CHECKING:
    from django_stubs_ext import StrPromise

type HealthCategory = Literal["action", "delay", "waiting", "review"]
type HealthTone = Literal["attention", "waiting", "review", "healthy"]
type ConsolePlacement = Literal["warning", "diagnostic", "history", "passive", "detail"]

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
    # The first plants concerned and how many more; then they stand for the count.
    plants: tuple[PlantLink, ...] = ()
    more_plants: int = 0
    since: datetime | None = None
    detail: str = ""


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
    placement: ConsolePlacement
    # Optional screen-only advice; `help` remains the fault-notice text.
    screen_help: StrPromise | None = None


WEATHER_SOURCE_LABELS: Mapping[Source, StrPromise] = {
    Source.ENSEMBLE: gettext_lazy("ECMWF ensemble"),
    Source.MET_OFFICE: gettext_lazy("Met Office global model"),
    Source.CLOUD_LAYERS: gettext_lazy("ECMWF cloud layers"),
    Source.ICON: gettext_lazy("German ICON model"),
    Source.WEATHERNEXT: gettext_lazy("Google WeatherNext 3 mean"),
    Source.IFS: gettext_lazy("ECMWF IFS"),
    Source.AIFS: gettext_lazy("ECMWF AIFS"),
    Source.GFS: gettext_lazy("NOAA GFS"),
}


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
            "forecast emails are not affected."
        ),
        gettext_lazy("Review the sender"),
        "action",
        "warning",
    ),
    "register_refusal_late": Presentation(
        gettext_lazy("Refusals not entered in İYS in time"),
        gettext_lazy("Three working days have passed. Enter them in İYS now."),
        gettext_lazy("Open the refusals"),
        "action",
        "warning",
    ),
    waiting.CHECK_KEY: Presentation(
        gettext_lazy("Steps waiting for you"),
        gettext_lazy("Customers see an incomplete or paused result until you act."),
        PLANTS,
        "waiting",
        "warning",
    ),
    "invalid_reminder_recipients": Presentation(
        gettext_lazy("Invalid forecast email recipients"),
        gettext_lazy("Ask the workspace administrator to correct the saved recipient addresses."),
        PLANTS,
        "action",
        "warning",
    ),
    "meter_identity_contradictions": Presentation(
        gettext_lazy("Meter settlement ID contradiction"),
        gettext_lazy(
            "EPİAŞ reported a different settlement ID for a plant. No settled production is "
            "read until you check both in the console; forecasts go on."
        ),
        PLANTS,
        "action",
        "warning",
    ),
    "tomorrow_missing": Presentation(
        gettext_lazy("Missing forecasts"),
        gettext_lazy(
            "Tomorrow's forecast was not saved 20 minutes after its time. Without it the daily "
            "email leaves without a forecast. The plant list gives the reason."
        ),
        PLANTS,
        "action",
        "warning",
    ),
    "forecasts_stopped": Presentation(
        gettext_lazy("Forecasts stopped after a change"),
        gettext_lazy(
            "The plant has had no forecast since its location or meter point changed. The plant"
            " list says what is missing."
        ),
        PLANTS,
        "action",
        "warning",
    ),
    "first_forecast_missing": Presentation(
        gettext_lazy("First forecast missing"),
        gettext_lazy(
            "The plant has had everything a forecast needs for two hours and still has none for "
            "tomorrow. The plant list gives the reason."
        ),
        PLANTS,
        "action",
        "warning",
    ),
    "past_difference": Presentation(
        gettext_lazy("Prepared forecast reuse suspended"),
        gettext_lazy("Check the server log for forecast differences or interrupted comparisons."),
        PLANTS,
        "action",
        "warning",
    ),
    "forecast_version_failed": Presentation(
        gettext_lazy("Forecasts by the earlier method"),
        gettext_lazy(
            "The newest method failed, so the one before it made the forecast; the email is not "
            "affected."
        ),
        PLANTS,
        "action",
        "warning",
    ),
    "forecast_version_broken": Presentation(
        gettext_lazy("Newest forecast method broken"),
        gettext_lazy(
            "It failed at plant after plant. The earlier method makes the forecasts until it is "
            "repaired."
        ),
        PLANTS,
        "action",
        "warning",
    ),
    "regular_mail_not_planned": Presentation(
        gettext_lazy("Forecast email not scheduled"),
        gettext_lazy(
            "The selected email time has passed and nothing will send it. Look at the plant and "
            "at the dispatcher in Operations."
        ),
        PLANTS,
        "action",
        "warning",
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
        "warning",
    ),
    "meter_days_missing": Presentation(
        gettext_lazy("No production from the meter"),
        gettext_lazy(
            "EPİAŞ has given fewer than 12 hours for each of the last three days. Look first "
            "whether EPİAŞ still publishes the plant's production, then at its market code."
        ),
        PLANTS,
        "action",
        "warning",
    ),
    "overdue_method_jobs": Presentation(
        gettext_lazy("Delayed morning updates"),
        gettext_lazy(
            "The first update is waiting or being retried. "
            "Without it tomorrow's forecast is missing."
        ),
        PLANTS,
        "action",
        "warning",
    ),
    "interrupted_method_jobs": Presentation(
        gettext_lazy("Interrupted morning updates"), RECOVERS, PLANTS, "action", "detail"
    ),
    "failed_method_jobs": Presentation(
        gettext_lazy("Failed morning updates"),
        gettext_lazy(
            "The plant's new forecast could not be made. The plant list gives the reason."
        ),
        PLANTS,
        "action",
        "warning",
    ),
    "plants_not_forecast_yet": Presentation(
        gettext_lazy("Plants not forecast yet"),
        gettext_lazy(
            "The plant's layout, limit or equipment is not forecast yet, or it is still "
            "gathering initial history. Open the plant to review it."
        ),
        PLANTS,
        "review",
        "warning",
    ),
    "production_above_power": Presentation(
        gettext_lazy("Production above the plant's details"),
        gettext_lazy(
            "The plant's details do not fit its production. Above level 1.20 its forecast carries "
            "a warning; from 1.55 it gets none. Ask the workspace administrator to check them."
        ),
        PLANTS,
        "review",
        "warning",
    ),
    "morning_weather_late": Presentation(
        gettext_lazy("Morning weather data late"),
        gettext_lazy("Some weather data was late on at least 3 mornings in the last 14 days."),
        PLANTS,
        "review",
        "history",
    ),
    "weather_unreadable": Presentation(
        gettext_lazy("Weather data unreadable"),
        gettext_lazy("The weather service sent data that could not be read."),
        PLANTS,
        "review",
        "history",
    ),
    "weather_model_silent": Presentation(
        gettext_lazy("Weather model silent"),
        gettext_lazy(
            "A weather model has brought nothing for three mornings. Forecasts go on without it, "
            "a little less exact."
        ),
        PLANTS,
        "review",
        "diagnostic",
    ),
    "weather_without_access": Presentation(
        gettext_lazy("Paid and free weather access refused"),
        gettext_lazy(
            "Past days and satellite light wait; forecasts have only the public "
            "store left. Settings shows whether they have new weather. Check the payment or the "
            "key now."
        ),
        gettext_lazy("Review weather collection"),
        "action",
        "warning",
    ),
    "weather_history_stopped": Presentation(
        gettext_lazy("Weather access refused or collection stopped"),
        gettext_lazy(
            "Settings shows which source brought the last weather, whether forecasts "
            "have it and what to do."
        ),
        gettext_lazy("Review weather collection"),
        "action",
        "warning",
    ),
    "weather_history_no_data": Presentation(
        gettext_lazy("Weather collection requests returned no data"),
        WEATHER_HISTORY_NO_DATA_HELP,
        gettext_lazy("Review weather collection"),
        "action",
        "warning",
    ),
    "weather_history_load_limit": Presentation(
        gettext_lazy("Weather collection at point limit"),
        gettext_lazy("Open Settings to review the point entry or monthly repair limit."),
        gettext_lazy("Review weather collection"),
        "review",
        "warning",
    ),
    "weather_centre_silent": Presentation(
        gettext_lazy("Weather source silent"),
        gettext_lazy(
            "One of the additional weather sources is past its usual arrival time or a forecast "
            "deadline without a new run. Forecasts go on without it, a little less exact."
        ),
        gettext_lazy("Review weather sources"),
        "action",
        "warning",
        screen_help=gettext_lazy(
            "A watched weather source is past its usual arrival time or a forecast deadline "
            "without a new run. Open Weather sources in Settings to inspect its last arrival "
            "and any hold."
        ),
    ),
    OLDER_WEATHER_UNREAD: Presentation(
        gettext_lazy("Older weather runs not arriving"),
        gettext_lazy(
            "For three days no older run of a weather source could be stored. Forecasts go on; "
            "new plants may wait longer for their past days. The server log names the reason."
        ),
        gettext_lazy("Review weather sources"),
        "action",
        "warning",
    ),
    "weather_grid_cell_changed": Presentation(
        gettext_lazy("Weather grid height changed"),
        gettext_lazy(
            "The weather service reported a new height for a weather series. "
            "Open occurrences stay visible until reviewed."
        ),
        gettext_lazy("Review grid changes"),
        "review",
        "warning",
    ),
    "open_market_incidents": Presentation(
        gettext_lazy("EPİAŞ data could not be read"),
        gettext_lazy(
            "Days of these plants are missing until EPİAŞ gives an answer that can be used."
        ),
        MARKET,
        "action",
        "warning",
    ),
    "paused_market_incidents": Presentation(
        gettext_lazy("Incidents on stopped feeds"),
        gettext_lazy("Checks resume when collection reopens."),
        MARKET,
        "review",
        "passive",
    ),
    "market_refused": Presentation(
        gettext_lazy("EPİAŞ does not answer or refuses us"),
        gettext_lazy(
            "No production or plan is read until it answers again; forecasts go on with what we"
            " have. If it refused our sign-in, Market collection says so."
        ),
        MARKET,
        "review",
        "diagnostic",
        screen_help=gettext_lazy(
            "EPİAŞ recently paused or refused requests. Open Market collection to check whether "
            "sign-in was rejected or requests are retrying."
        ),
    ),
    "overdue_market_acquisitions": Presentation(
        gettext_lazy("Delayed production readings from EPİAŞ"),
        gettext_lazy(
            "The readings have not started or will not end before the morning. See Market "
            "collection."
        ),
        MARKET,
        "delay",
        "diagnostic",
    ),
    "interrupted_market_acquisitions": Presentation(
        gettext_lazy("Interrupted shared meter collection"), RECOVERS, MARKET, "action", "detail"
    ),
    "missing_market_prices": Presentation(
        gettext_lazy("Missing market prices"),
        gettext_lazy(
            "A day's final prices are missing. It is tried again by itself; check the market "
            "account."
        ),
        MARKET,
        "action",
        "warning",
    ),
    DOLLAR_RATE_UNREAD: Presentation(
        gettext_lazy("Dollar rates not read"),
        gettext_lazy(
            "For a day some of the central bank's dollar rates have not been read. They are asked "
            "for again by themselves; until then plants paid in dollars have no TL price on those "
            "days. The server log names what the bank answered."
        ),
        gettext_lazy("Open market rates"),
        "action",
        "warning",
    ),
    "official_schedule_incidents": Presentation(
        gettext_lazy("Official schedule collection incidents"),
        gettext_lazy(
            "Official catalogue or unit schedule collection hit an unresolved "
            "provider, revision, or schema error. Review affected scopes in Operations."
        ),
        gettext_lazy("Review official schedule incidents"),
        "action",
        "warning",
    ),
    "final_plan_incidents": Presentation(
        gettext_lazy("Final plan collection incidents"),
        gettext_lazy(
            "Final KGÜP collection will retry automatically. "
            "Check the affected units and the provider response."
        ),
        gettext_lazy("Review final plan incidents"),
        "action",
        "warning",
    ),
    "stopped_official_schedule_incidents": Presentation(
        gettext_lazy("Open incidents on stopped official units"),
        gettext_lazy(
            "These units were stopped after all subscribers left. "
            "Their open incidents remain recorded and alarm again immediately if reopened."
        ),
        gettext_lazy("Review stopped official units"),
        "review",
        "passive",
    ),
    "official_schedule_capacity_refused": Presentation(
        gettext_lazy("Official plans rejected by plant capacity"),
        gettext_lazy(
            "The official plan exceeded ten times the plant's registered power ceiling, "
            "so no plan was saved for this plant. Check the plant's capacity or mapping."
        ),
        gettext_lazy("Review affected plants"),
        "action",
        "warning",
    ),
    "market_response_changed": Presentation(
        gettext_lazy("EPİAŞ data could not be read"),
        gettext_lazy(
            "EPİAŞ answered with values that could not be used, so these days are missing. Check "
            "the plant's capacity."
        ),
        METERING,
        "action",
        "warning",
    ),
    "overdue_notifications": Presentation(
        gettext_lazy("Delayed forecast emails"),
        gettext_lazy(
            "The email's time has passed and it has not left. It is tried again by itself; "
            "Operations shows the reason."
        ),
        EMAILS,
        "action",
        "warning",
    ),
    "failed_notifications": Presentation(
        gettext_lazy("Forecast emails that failed or may not have arrived"),
        gettext_lazy(
            "The customer may have no email today. Before you send it again, look in the mail "
            "account's sent folder."
        ),
        EMAILS,
        "review",
        "history",
    ),
    "missed_notifications": Presentation(
        gettext_lazy("Forecast emails that were never sent"),
        gettext_lazy(
            "Their time ran out, so the customer got no email. Operations shows each of them."
        ),
        EMAILS,
        "review",
        "history",
    ),
    "mail_authentication_failures": Presentation(
        gettext_lazy("The mail account refuses us"),
        gettext_lazy("No email leaves until its access is renewed."),
        EMAILS,
        "review",
        "diagnostic",
        screen_help=gettext_lazy(
            "A forecast email hit an SMTP refusal. Open forecast email history to inspect the "
            "recorded error and check mail account access."
        ),
    ),
    "paused_notifications": Presentation(
        gettext_lazy("Paused forecast email send times"),
        gettext_lazy(
            "A plant's recipient list is over the limit, empty or holds an invalid address. "
            "Ask the workspace administrator to correct it."
        ),
        EMAILS,
        "review",
        "history",
    ),
    "overdue_outbound_mail": Presentation(
        gettext_lazy("Delayed account and invitation emails"),
        gettext_lazy(
            "Someone may be waiting for a sign-in code or an invitation. They are tried again "
            "by themselves."
        ),
        OUTBOUND,
        "action",
        "warning",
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
        "history",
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
        "history",
    ),
    "unavailable_forecasts": Presentation(
        gettext_lazy("Forecast emails without a forecast"),
        gettext_lazy(
            "The customer got an email without the forecast. The plant's page gives the reason."
        ),
        EMAILS,
        "review",
        "history",
    ),
    "partial_forecasts": Presentation(
        gettext_lazy("Forecast emails with missing hours"),
        gettext_lazy(
            "The customer got a forecast without some hours. The saved forecast is on the "
            "plant's page."
        ),
        EMAILS,
        "review",
        "history",
    ),
    "unchecked_outage_notifications": Presentation(
        gettext_lazy("Forecast emails sent without checking outages"),
        gettext_lazy(
            "The plant's outage records could not be read, so the forecast may ignore an "
            "outage. Open them; the check runs by itself once they can be read."
        ),
        EMAILS,
        "action",
        "warning",
    ),
    "overdue_metering": Presentation(
        gettext_lazy("Delayed production collection"),
        gettext_lazy("Production has not been read on time."),
        METERING,
        "delay",
        "diagnostic",
    ),
    "interrupted_metering": Presentation(
        gettext_lazy("Interrupted production collection"), RECOVERS, METERING, "action", "detail"
    ),
    "failed_metering": Presentation(
        gettext_lazy("Failed production collection"),
        gettext_lazy(
            "Review the recorded error, target period and reported-production connection."
        ),
        METERING,
        "review",
        "warning",
    ),
    "overdue_production_imports": Presentation(
        gettext_lazy("Delayed production imports"),
        gettext_lazy("A production file has waited too long to be read."),
        IMPORTS,
        "delay",
        "diagnostic",
    ),
    "interrupted_production_imports": Presentation(
        gettext_lazy("Interrupted production imports"), RECOVERS, IMPORTS, "action", "detail"
    ),
    "failed_production_imports": Presentation(
        gettext_lazy("Failed production imports"),
        gettext_lazy("A production file could not be read in the last 7 days. Open the plant."),
        IMPORTS,
        "review",
        "history",
        screen_help=gettext_lazy(
            "A production file exhausted its attempts and stopped. Open the plant."
        ),
    ),
    "overdue_forecast_updates": Presentation(
        gettext_lazy("Delayed forecast updates"),
        gettext_lazy("A forecast update after an outage or capacity change is late."),
        PLANTS,
        "action",
        "warning",
    ),
    "failed_forecast_updates": Presentation(
        gettext_lazy("Failed forecast updates"),
        gettext_lazy(
            "The forecast of a coming day lacks an outage or capacity change. It is tried again "
            "every hour."
        ),
        PLANTS,
        "action",
        "warning",
    ),
}


def action_url(key: str) -> str:
    scope = check(key).scope
    if scope.startswith("market_"):
        return reverse("admin:workspace_market_collection")
    if scope == "dollar_rates":
        return reverse("admin:workspace_market_rules")
    if scope == "forecast_past":
        return reverse("admin:workspace_plants")
    if scope == "grid":
        return reverse("admin:workspace_weather_grid")
    if scope == "weather":
        return f"{reverse('admin:workspace_settings')}?issue={key}#weather-history"
    if scope in ("weather_centres", "older_weather"):
        return f"{reverse('admin:workspace_settings')}#weather-sources"
    if scope in ("plants", "sites"):
        return f"{reverse('admin:workspace_plants')}?issue={key}"
    if key == "uncertain_outbound_mail":
        return f"{reverse('admin:notifications_outboundmail_changelist')}?status__exact=uncertain"
    if scope == "outreach":
        return reverse("admin:workspace_email_sender")
    if scope == "outreach_refusals":
        return reverse("admin:workspace_email_refusals")
    if scope == "mail":
        return reverse("admin:notifications_outboundmail_changelist")
    return f"{reverse('admin:workspace_operations')}?issue={key}#{scope}-title"


def presented(key: str, count: int) -> HealthCheck:
    presentation = PRESENTATION[key]
    return HealthCheck(
        key=key,
        label=str(presentation.label),
        count=count,
        help=str(presentation.screen_help or presentation.help),
        action_url=action_url(key),
        action_label=str(presentation.action_label),
        category=presentation.category,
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
    return replace(found, category="review", help=f"{note}{advice}")


@dataclass(frozen=True)
class Machinery:
    """A fault of the system itself, with its place on the operations page."""

    label: StrPromise
    help: StrPromise
    # None where the page shows nothing more of it.
    section: Literal["dispatch", "queues"] | None
    category: HealthCategory
    placement: ConsolePlacement


MACHINERY: Mapping[str, Machinery] = {
    "restore_hold": Machinery(
        gettext_lazy("Background work held after a restore"),
        gettext_lazy(
            "Nothing the restored database held open is sent and no scheduled work runs "
            "until the hold is lifted."
        ),
        "dispatch",
        "action",
        "warning",
    ),
    "broker": Machinery(
        gettext_lazy("Message broker not answering"),
        gettext_lazy("Forecast and email work has stopped."),
        "queues",
        "action",
        "warning",
    ),
    "unconsumed_queues": Machinery(
        gettext_lazy("Background work is not picked up"),
        gettext_lazy("Forecasts or emails are waiting and nothing works on them."),
        "queues",
        "action",
        "warning",
    ),
    "missing_queues": Machinery(
        gettext_lazy("Missing message queues"),
        gettext_lazy("Forecast or email work is not picked up."),
        "queues",
        "action",
        "warning",
    ),
    "plant_link": Machinery(
        gettext_lazy("Plant links need attention"),
        gettext_lazy("Check account access, the last reading and calls waiting for quota."),
        None,
        "action",
        "warning",
    ),
    "dispatch": Machinery(
        gettext_lazy("Dispatcher phases needing attention"),
        gettext_lazy("Scheduled work has stopped running."),
        "dispatch",
        "action",
        "warning",
    ),
    "dead_letters": Machinery(
        gettext_lazy("Work that ended with an unexpected error"),
        gettext_lazy("The queue does not try it again. The entries disappear after a week."),
        "queues",
        "review",
        "history",
    ),
    "heavy_statement": Machinery(
        gettext_lazy("One query takes most of the database's time"),
        gettext_lazy(
            "Pages and forecasts may be slow. If it stays for hours, the query needs a repair."
        ),
        None,
        "review",
        "diagnostic",
    ),
}
_SECTION_LINKS = {
    "dispatch": gettext_lazy("Review dispatcher"),
    "queues": gettext_lazy("Review queues"),
}


def _heavy_statement_detail(report: HealthReport) -> str:
    if report.heavy_statement_taken_at is None:
        return ""
    return _("Sampled %(when)s") % {
        "when": date_format(timezone.localtime(report.heavy_statement_taken_at), "j M Y, H:i")
    }


def _machinery_checks(report: HealthReport, placement: ConsolePlacement) -> list[HealthCheck]:
    phases = [str(state.phase.label) for state in report.phases if not state.healthy]
    operations = reverse("admin:workspace_operations")
    counts = {
        "restore_hold": int(report.restore_hold is not None),
        "broker": int(report.broker_unreachable),
        "unconsumed_queues": len(report.unconsumed_queues),
        "missing_queues": len(report.missing_queues),
        "dispatch": len(phases),
        "plant_link": len(report.link_issues),
        "dead_letters": report.dead_letters,
        "heavy_statement": int(report.heavy_statement is not None),
    }
    return [
        HealthCheck(
            key=key,
            label=str(found.label),
            count=counts[key],
            help=f"{found.help} ({', '.join(phases)})" if key == "dispatch" else str(found.help),
            action_url=f"{operations}#{found.section}-title" if found.section else "",
            action_label=str(_SECTION_LINKS[found.section]) if found.section else "",
            category=found.category,
            detail=_heavy_statement_detail(report) if key == "heavy_statement" else "",
        )
        for key, found in MACHINERY.items()
        if found.placement == placement and counts[key]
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


def placement_of(key: str) -> ConsolePlacement:
    if key in PRESENTATION:
        return PRESENTATION[key].placement
    return MACHINERY[key].placement


def _console_seen(report: HealthReport, key: str) -> int:
    seen = report.counts[key]
    if key == "weather_history_stopped":
        return max(0, seen - report.closed_weather_refusals)
    return seen


def _check_detail(report: HealthReport, key: str) -> str:
    if key == "weather_centre_silent" and report.silent_weather_sources:
        return ", ".join(
            str(WEATHER_SOURCE_LABELS[source]) for source in report.silent_weather_sources
        )
    return ""


def _check_since(report: HealthReport, key: str) -> datetime | None:
    if key == "weather_history_stopped":
        return report.weather_stopped_since
    if key in ("weather_centre_silent", "heavy_statement"):
        return None
    return report.since.get(key)


def _placed_checks(report: HealthReport, placement: ConsolePlacement) -> list[HealthCheck]:
    checks = [
        *_machinery_checks(report, placement),
        *(
            replace(
                presented_with_silent(key, seen, silent),
                detail=_check_detail(report, key),
            )
            for key, item in PRESENTATION.items()
            if item.placement == placement
            and (seen := _console_seen(report, key)) + (silent := report.silent_counts.get(key, 0))
        ),
    ]
    dated = [replace(row, since=_check_since(report, row.key)) for row in checks]
    return _one_market_row(dated)


def summarize_health(report: HealthReport) -> HealthSummary:
    return titled(_placed_checks(report, "warning"), report.checked_at)


def operations_diagnostics(report: HealthReport) -> tuple[HealthCheck, ...]:
    return tuple(_placed_checks(report, "diagnostic"))


def operations_history(report: HealthReport) -> tuple[HealthCheck, ...]:
    return tuple(_placed_checks(report, "history"))


def internal_checks(report: HealthReport) -> tuple[HealthCheck, ...]:
    return tuple(
        presented(key, count)
        for key, count in report.internal_counts.items()
        if count and (item := PRESENTATION.get(key)) is not None and item.placement == "warning"
    )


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
    since = min((item.since for item in (incidents, own) if item.since), default=None)
    shown = replace(worse, key=incidents.key, count=max(incidents.count, own.count), since=since)
    return [shown if item is incidents else item for item in checks if item is not own]


def titled(checks: list[HealthCheck], checked_at: datetime) -> HealthSummary:
    ordered = tuple(sorted(checks, key=lambda item: CATEGORY_ORDER.index(item.category)))
    categories = {item.category for item in ordered}
    if "action" in categories:
        return HealthSummary(_("Action needed"), "attention", ordered, checked_at)
    if "waiting" in categories:
        return HealthSummary(_("Work is waiting for you"), "waiting", ordered, checked_at)
    if "review" in categories:
        return HealthSummary(_("Outcomes need review"), "review", ordered, checked_at)
    return HealthSummary(_("Healthy"), "healthy", (), checked_at)


def own_check(issue: str, scopes: frozenset[Scope]) -> Check | None:
    """The console check a page filters by; a page ignores the other pages' keys."""
    if issue not in PRESENTATION or (selected := check(issue)).scope not in scopes:
        return None
    return selected
