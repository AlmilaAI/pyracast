from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from django.db.models import Q
from django.utils import timezone
from django.utils.formats import date_format, number_format
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext

from pyracast.forecast_method.contract import Member
from pyracast.forecast_method.levels import MIN_METER_DAYS
from pyracast.metering.status import meter_silence
from pyracast.method_forecasts.models import MethodSlotJob
from pyracast.method_forecasts.readiness import (
    ForecastReason,
    ForecastWaitCode,
    HistoryProgress,
    ProductionDataRemedy,
    ProgressBasis,
    not_forecast_yet_reasons_by_region,
    plants_forecast_reasons,
    with_readiness,
)
from pyracast.method_forecasts.scheduler import (
    late_mornings,
    missing_tomorrow_reference,
    silent_models,
    unreadable_weather,
)
from pyracast.method_forecasts.slots import failed_mornings
from pyracast.notifications.event_messages import Step, awaited_step
from pyracast.notifications.models import ReminderSchedule
from pyracast.orchestration.delivery_health import Window, check, listed
from pyracast.plants.capacity import local_day
from pyracast.plants.models import MethodIssueStatus, Plant
from pyracast.platform_admin.health import PRESENTATION
from pyracast.regions.review import beginning

if TYPE_CHECKING:
    from django_stubs_ext import StrPromise


def moment(at: datetime) -> str:
    return date_format(timezone.localtime(at), "j M Y, H:i")


def late_weather_reasons(window: Window) -> dict[int, tuple[str, ...]]:
    return {
        region_id: (
            _(
                "Weather data late on %(count)s mornings in the last 14 days (last: %(day)s): "
                "%(models)s"
            )
            % {
                "count": late.count,
                "day": date_format(timezone.localtime(late.last_at), "j M Y"),
                "models": ", ".join(late.members),
            },
        )
        for region_id, late in late_mornings(window.now).items()
    }


def unreadable_reasons(window: Window) -> dict[int, tuple[str, ...]]:
    names = tuple(f"unreadable_{member.value}" for member in Member)
    rows = unreadable_weather(window.now).values_list(
        "job__plant__region_id", "job__plant__region__timezone", "job__slot_at", *names
    )
    result = {}
    for region, zone, reference, *flags in rows:
        day = date_format(reference.astimezone(ZoneInfo(zone)), "j M Y")
        result[region] = tuple(
            _("%(model)s: unreadable at the morning update of %(day)s")
            % {"model": member.value, "day": day}
            for member, flag in zip(Member, flags, strict=True)
            if flag
        )
    return result


def silent_model_reasons(window: Window) -> dict[int, tuple[str, ...]]:
    silent = silent_models(window.now)
    regions = listed(check("weather_model_silent"), window).values_list("pk", flat=True)
    return {
        region_id: (
            _("No weather for three mornings: %(models)s")
            % {"models": ", ".join(silent.get(region_id, ()))},
        )
        for region_id in regions
    }


def _history_text(progress: HistoryProgress) -> str:
    preliminary = progress.basis == ProgressBasis.PRELIMINARY
    if progress.meter_hours < progress.required_meter_hours:
        template = (
            _(
                "Gathering history (preliminary check, as of %(date)s): up to %(days)s of"
                " %(required_days)s days, %(meter_hours)s of %(required_meter_hours)s "
                "hours."
            )
            if preliminary
            else _(
                "Gathering history: %(days)s of %(required_days)s days, %(meter_hours)s "
                "of %(required_meter_hours)s hours, as of %(date)s."
            )
        )
    else:
        template = (
            _(
                "Gathering history (preliminary check, as of %(date)s): up to %(days)s of"
                " %(required_days)s days."
            )
            if preliminary
            else _("Gathering history: %(days)s of %(required_days)s days, as of %(date)s.")
        )
    return template % {
        "date": date_format(progress.as_of, "j F"),
        "days": min(progress.meter_days, progress.required_meter_days),
        "required_days": progress.required_meter_days,
        "meter_hours": progress.meter_hours,
        "required_meter_hours": progress.required_meter_hours,
    }


def _layout_texts(reason: ForecastReason) -> tuple[str, ...]:
    code = ForecastWaitCode
    if reason.code == code.UNSUPPORTED_MOUNTING:
        if reason.other_description:
            return (
                _("Mount not modelled: %(description)s")
                % {"description": reason.other_description},
            )
        return (_("Mounting type not supported."),)
    if reason.code == code.UNSUPPORTED_SITE_EQUIPMENT:
        texts = []
        if reason.storage_present:
            texts.append(_("Storage is behind the measured meter."))
        if reason.other_generation_present:
            texts.append(_("Other generation shares the net-export meter."))
        return tuple(texts)
    return (
        {
            code.UNDECLARED_ARRAY_DIRECTION: _(
                "Fixed array direction is assumed. Declare the direction the panels face."
            ),
            code.EXPORT_LIMIT_NOT_KNOWN: _("Export limit is not known."),
            code.EXPORT_LIMIT_ZERO: _("Export limit is zero."),
            code.EXPORT_LIMIT_BELOW_INVERTER_CAPACITY: _(
                "Export limit is below declared inverter capacity."
            ),
            code.MISSING_INVERTER_CAPACITY: _(
                "Inverter capacity is not known for this inverter-output meter."
            ),
        }[reason.code],
    )


def console_reason_texts(reason: ForecastReason) -> tuple[str, ...]:
    if reason.first_day is not None:
        return tuple(
            _("From %(date)s: %(reason)s")
            % {"date": date_format(reason.first_day, "j F Y"), "reason": text}
            for text in _layout_texts(reason)
        )
    if reason.progress is not None:
        return (_history_text(reason.progress),)
    if reason.remedy is not None:
        return (
            {
                ProductionDataRemedy.MARKET_CODE: _(
                    "No production data yet (market code missing)."
                ),
                ProductionDataRemedy.MARKET_CODE_CONNECT: _(
                    "No production data yet (market code awaiting connection)."
                ),
                ProductionDataRemedy.MARKET_CODE_CORRECT: _(
                    "No production data yet (market code not found)."
                ),
                ProductionDataRemedy.MARKET_CODE_REVIEW: _(
                    "No production data yet (market code in review)."
                ),
                ProductionDataRemedy.MARKET_CODE_HELD: _(
                    "No production data yet (market code connection stopped)."
                ),
                ProductionDataRemedy.MARKET_CODE_CHECKING: _(
                    "No production data yet (checking market code)."
                ),
                ProductionDataRemedy.MARKET_CODE_CHECKING_AGREED: _(
                    "No production data yet (checking agreed market code)."
                ),
                ProductionDataRemedy.MARKET_CODE_CONNECTING: _(
                    "No production data yet (connecting market code)."
                ),
                ProductionDataRemedy.AWAITING_MARKET_READINGS: _(
                    "No production data yet (waiting for connected meter readings)."
                ),
                ProductionDataRemedy.PRODUCTION_FILE: _(
                    "No production data yet (no uploaded file)."
                ),
                ProductionDataRemedy.PRODUCTION_FILE_OR_MARKET_CODE: _("No production data yet."),
                ProductionDataRemedy.PRODUCTION_FILE_RECEIVED: _(
                    "No production data yet (production file received)."
                ),
            }[reason.remedy],
        )
    if reason.code == ForecastWaitCode.PRODUCTION_ABOVE_OUTAGE and reason.mean_level is not None:
        return (
            _("Production is higher than the recorded outage allows: level %(level)s.")
            % {"level": number_format(reason.mean_level, 2)},
        )
    if reason.mean_level is not None:
        return (
            _(
                "Production is higher than the plant's details allow: level %(level)s. Check the "
                "panel power (DC), panel direction, meter point and the unit of the production "
                "values."
            )
            % {"level": number_format(reason.mean_level, 2)},
        )
    return (
        {
            ForecastWaitCode.IN_REVIEW: _("Waiting for approval."),
            ForecastWaitCode.WAITING_FOR_WEATHER_DATA: _("Waiting for weather data."),
            ForecastWaitCode.GATHERING_HISTORY: _(
                "Forecasting starts once %(days)s days of output are available."
            )
            % {"days": MIN_METER_DAYS},
        }[reason.code],
    )


def asked_step_notes(region_ids: Collection[int], now: datetime) -> dict[int, str]:
    """What a firm still has to do although we asked by email."""
    asked = ReminderSchedule.objects.filter(
        region__in=region_ids, enabled=True, step_asked_on__isnull=False
    ).select_related("region")
    return {
        schedule.region_id: _asked_step_note(
            step, schedule.step_asked_on, schedule.step_asked_again_on
        )
        for schedule in asked
        if schedule.step_asked_on is not None and (step := awaited_step(schedule, now))
    }


def _asked_step_note(step: Step, *mailed_on: date | None) -> str:
    days = ", ".join(date_format(day, "j M Y") for day in mailed_on if day)
    return _("Waits for the company: %(step)s. Step emails: %(days)s.") % {
        "step": step.link_label,
        "days": days,
    }


def not_forecast_yet_reasons(window: Window) -> dict[int, tuple[str, ...]]:
    waiting = not_forecast_yet_reasons_by_region(window.now)
    asked = asked_step_notes(waiting, window.now)
    return {
        region_id: (
            *(text for reason in reasons for text in console_reason_texts(reason)),
            *([asked[region_id]] if region_id in asked else ()),
        )
        for region_id, reasons in waiting.items()
    }


def stopped_forecast_reasons(window: Window) -> dict[int, tuple[str, ...]]:
    reasons = not_forecast_yet_reasons(window)
    stopped = listed(check("forecasts_stopped"), window).values_list("pk", flat=True)
    return {region_id: reasons.get(region_id, ()) for region_id in stopped}


def missing_tomorrow(now: datetime, zone: str) -> date:
    return local_day(missing_tomorrow_reference(now), zone) + timedelta(days=1)


def missing_tomorrow_reasons(window: Window) -> dict[int, tuple[str, ...]]:
    regions = list(listed(check("tomorrow_missing"), window).values_list("pk", flat=True))
    by_day: dict[date, list[Plant]] = {}
    for plant in with_readiness(Plant.objects.filter(region__in=regions), window.now):
        day = missing_tomorrow(window.now, plant.region.timezone)
        by_day.setdefault(day, []).append(plant)
    return {
        plant.region_id: tuple(
            text for reason in reasons[plant.pk] for text in console_reason_texts(reason)
        )
        for day, plants in by_day.items()
        for reasons in (plants_forecast_reasons(plants, now=window.now, target_date=day),)
        for plant in plants
    }


def above_power_reasons(window: Window) -> dict[int, tuple[str, ...]]:
    regions = listed(check("production_above_power"), window).values_list("pk", flat=True)
    return {region_id: console_reason_texts(window.above_power[region_id]) for region_id in regions}


FAILED_MORNING_REASONS: Mapping[str, StrPromise] = {
    MethodIssueStatus.FACTS_INCOMPLETE: gettext_lazy("the plant's details are incomplete."),
    MethodIssueStatus.NO_CONFIGURATION: gettext_lazy("the plant has no technical details."),
    MethodIssueStatus.TOO_FEW_MEMBERS: gettext_lazy("too few weather runs arrived."),
    MethodIssueStatus.ATTEMPTS_EXHAUSTED: gettext_lazy("all attempts were used up."),
    MethodIssueStatus.METHOD_ERROR: gettext_lazy("the forecast could not be calculated."),
}


def failed_morning_reasons(window: Window) -> dict[int, tuple[str, ...]]:
    regions = list(listed(check("failed_method_jobs"), window).values_list("pk", flat=True))
    jobs = (
        failed_mornings()
        .filter(plant__region__in=regions)
        .order_by("-slot_at")
        .values_list("plant__region_id", "slot_at", "last_error")
    )
    reasons: dict[int, tuple[str, ...]] = {region_id: () for region_id in regions}
    for region_id, slot_at, error in jobs:
        text = _("Morning update of %(slot)s: %(reason)s") % {
            "slot": moment(slot_at),
            "reason": FAILED_MORNING_REASONS.get(error, error),
        }
        reasons[region_id] = (*reasons[region_id], text)
    return reasons


def missing_first_forecast_reasons(window: Window) -> dict[int, tuple[str, ...]]:
    regions = list(listed(check("first_forecast_missing"), window).values_list("pk", flat=True))
    tried = (
        MethodSlotJob.objects.filter(
            ~Q(last_error=""),
            plant__region__in=regions,
            slot_at__gte=beginning("plant__region__", window.now),
        )
        .order_by("plant__region_id", "-slot_at")
        .distinct("plant__region_id")
        .values_list("plant__region_id", "slot_at", "last_error")
    )
    reasons: dict[int, tuple[str, ...]] = dict.fromkeys(
        regions, (_("No forecast has been tried yet."),)
    )
    for region_id, slot_at, error in tried:
        text = _("Last attempt, %(slot)s: %(reason)s") % {
            "slot": moment(slot_at),
            "reason": FAILED_MORNING_REASONS.get(error, error),
        }
        reasons[region_id] = (text,)
    return reasons


def silent_meter_reasons(window: Window) -> dict[int, tuple[str, ...]]:
    listed_regions = listed(check("meter_days_missing"), window).values_list("pk", flat=True)
    silence = meter_silence(window.now)
    if silence.giving:
        elsewhere = ngettext(
            "Data still comes for %(count)s other plant. Check that EPİAŞ still publishes this "
            "one and that its market code is right.",
            "Data still comes for %(count)s other plants. Check that EPİAŞ still publishes this "
            "one and that its market code is right.",
            silence.giving,
        ) % {"count": silence.giving}
    elif len(silence.last_days) > 1:
        elsewhere = _(
            "No other plant has data for these days either. Look first at EPİAŞ and at market "
            "collection."
        )
    else:
        elsewhere = str(PRESENTATION["meter_days_missing"].help)
    return {
        region_id: (
            _("Last day with data: %(day)s.") % {"day": date_format(last_day, "j M Y")}
            if (last_day := silence.last_days.get(region_id))
            else _("EPİAŞ has not given a day of data yet."),
            elsewhere,
        )
        for region_id in listed_regions
    }


REASONS: Mapping[str, Callable[[Window], dict[int, tuple[str, ...]]]] = {
    "morning_weather_late": late_weather_reasons,
    "weather_unreadable": unreadable_reasons,
    "weather_model_silent": silent_model_reasons,
    "plants_not_forecast_yet": not_forecast_yet_reasons,
    "tomorrow_missing": missing_tomorrow_reasons,
    "forecasts_stopped": stopped_forecast_reasons,
    "first_forecast_missing": missing_first_forecast_reasons,
    "production_above_power": above_power_reasons,
    "failed_method_jobs": failed_morning_reasons,
    "meter_days_missing": silent_meter_reasons,
}
