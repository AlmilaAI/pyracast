"""The two deletions of forecasts of past days, pressed as their console pages press them."""

from datetime import date, datetime

from django.contrib.auth.models import User

from pyracast.accounts.authorization import Platform
from pyracast.method_forecasts.forecast_deletion import (
    delete_estimates,
    delete_live_forecasts,
    estimate_deletion,
    live_deletion,
    plant_name,
)
from pyracast.method_forecasts.models import RetrospectiveRequest
from pyracast.notifications.issue_mail_status import forget_forecasts, named_in_open_mail
from pyracast.plants.models import Plant

ASKED = "The firm, by phone on 30 December"


def estimates_seen(plant: Plant, first: date, last: date, now: datetime) -> str:
    return estimate_deletion(plant, first, last, now=now).seen


def remove_estimates(
    plant: Plant, first: date, last: date, *, by: User, now: datetime, seen: str | None = None
) -> RetrospectiveRequest | None:
    return delete_estimates(
        Platform(by),
        plant.region_id,
        first,
        last,
        seen=estimates_seen(plant, first, last, now) if seen is None else seen,
        now=now,
        forget_mails=forget_forecasts,
    )


def remove_live(
    plant: Plant,
    first: date,
    last: date,
    *,
    by: User,
    now: datetime,
    seen: str | None = None,
    typed_name: str | None = None,
) -> RetrospectiveRequest | None:
    if seen is None:
        seen = live_deletion(
            plant, first, last, now=now, named_in_open_mail=named_in_open_mail
        ).seen
    return delete_live_forecasts(
        Platform(by),
        plant.region_id,
        first,
        last,
        seen=seen,
        typed_name=plant_name(plant) if typed_name is None else typed_name,
        asked_by=ASKED,
        now=now,
        named_in_open_mail=named_in_open_mail,
        forget_mails=forget_forecasts,
    )
