from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import cast
from zoneinfo import ZoneInfo

from django.utils.formats import date_format, number_format
from django.utils.translation import get_language, pgettext

from pyracast.plants.display_units import round_energy_decimal
from pyracast.plants.report_identity import MailIdentity, mail_export_stem


def day_text(day: date) -> str:
    return date_format(day, pgettext("forecast mail day", "D j M Y"))


def assumed_day(day: date) -> str:
    return date_format(day, pgettext("forecast mail assumed day", "j M Y"))


def recorded_day(day: date, today: date) -> str:
    return date_format(day, "j F" if day.year == today.year else "j F Y")


def subject_day(day: date) -> str:
    return date_format(day, pgettext("forecast mail subject day", "D j M"))


def long_day(day: date) -> str:
    return date_format(day, pgettext("forecast mail sentence day", "l j F Y"))


def nearby_day(day: date) -> str:
    """For a day at most a few months ahead."""
    return date_format(day, pgettext("forecast mail sentence day without year", "l j F"))


_IN_TURKISH_MONTH = ["ta", "ta", "ta", "da", "ta", "da", "da", "ta", "de", "de", "da", "ta"]


def on_day(day: date) -> str:
    """The day inside a sentence about it; in Turkish the month carries the ending."""
    text = date_format(day, "j F")
    return f"{text}'{_IN_TURKISH_MONTH[day.month - 1]}" if get_language() == "tr" else text


def moment_text(moment: datetime) -> str:
    return date_format(moment, pgettext("forecast mail time", "j M Y, H:i"))


def update_moment_text(moment: datetime, *, timezone: str, today: date) -> str:
    local = moment.astimezone(ZoneInfo(timezone))
    if local.date() == today:
        return date_format(local, "H:i")
    if local.year == today.year:
        return date_format(local, pgettext("forecast mail update short time", "j M, H:i"))
    return moment_text(local)


def utc_offset(moment: datetime) -> str:
    minutes = round(cast(timedelta, moment.utcoffset()).total_seconds() / 60)
    hours, rest = divmod(abs(minutes), 60)
    return f"UTC{'-' if minutes < 0 else '+'}{hours}" + (f":{rest:02d}" if rest else "")


def energy_number(value: float, *, scale: int = 1, decimals: int = 2) -> str:
    """Half away from zero from the exact decimal value, matching workbook and screens."""
    rounded = round_energy_decimal(value, scale=scale, decimals=decimals)
    return number_format(rounded, decimal_pos=decimals, force_grouping=True)


def _power_number_decimal(value: float, scale: int, decimals: int) -> Decimal:
    stored = Decimal(f"{value:.16g}")
    if scale == 1000:
        stored = stored.scaleb(3)
    quantum = Decimal(1).scaleb(-decimals)
    with localcontext(prec=max(28, stored.adjusted() + decimals + 2)):
        return stored.quantize(quantum, ROUND_HALF_UP) + 0


def panel_power_number(value_mw: float, *, scale: int = 1, decimals: int = 2) -> str:
    rounded = _power_number_decimal(value_mw, scale, max(decimals, 2))
    fraction = format(rounded, "f").partition(".")[2].rstrip("0")
    return number_format(rounded, decimal_pos=len(fraction), force_grouping=True)


def file_name(plant: MailIdentity, day: date, edition: str | None) -> str:
    clock = f"-{edition.replace(':', '')}" if edition else ""
    return f"{mail_export_stem(plant)}-{day.isoformat()}{clock}.xlsx"
