import hashlib
from dataclasses import dataclass
from datetime import datetime

from django.db import OperationalError
from django.db.models import Exists, OuterRef, QuerySet
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from pyracast.errors import DomainError, ErrorCode
from pyracast.outreach.comparison_table import comparison_table, table_name
from pyracast.outreach.evidence import read_evidence
from pyracast.outreach.figures import Figures, LeftOut, Period, Reason, compare
from pyracast.outreach.models import Comparison, OutreachMail
from pyracast.outreach.people import Firm, team
from pyracast.outreach.statement import shown_periods, write_statement
from pyracast.plants.models import Plant


def comparable_plants(firm: Firm) -> QuerySet[Plant]:
    if firm.tenant_id is None:
        return Plant.objects.none()
    return (
        Plant.objects.active()
        .filter(region__tenant_id=firm.tenant_id, current_configuration__isnull=False)
        .select_related("region", "current_configuration")
        .order_by("name", "pk")
    )


@dataclass(frozen=True, slots=True)
class Compared:
    """One plant's closed months, read and judged once."""

    plant: Plant
    read_at: datetime
    figures: Figures
    public: bool

    @property
    def seen(self) -> str:
        """Names exactly these figures, so nobody sends others than the ones looked at."""
        shown = [
            (period.first, period.last, period.reason, period.errors, len(period.counted))
            for period in self.figures.offered
        ]
        return hashlib.sha256(repr((self.plant.pk, self.public, shown)).encode()).hexdigest()

    def freeze(self, period: Period) -> Comparison:
        """Not saved yet: the mail that shows it saves it."""
        longest = self.figures.longest
        shown = shown_periods(period, longest)
        return Comparison(
            plant=self.plant,
            plant_name=self.plant.name,
            first_month=period.first,
            last_month=period.last,
            public=self.public,
            statement=write_statement(self.plant.name, period, longest, public=self.public),
            table=comparison_table(self.plant.name, shown, self.read_at, public=self.public),
            table_name=table_name(self.plant.name, period),
            created_at=self.read_at,
        )


def compare_plant(plant: Plant, now: datetime) -> Compared:
    try:
        evidence = read_evidence(plant, now)
    except OperationalError as error:
        raise DomainError(
            ErrorCode.INVALID_REQUEST, _("Reading this plant took too long. Try again."), status=503
        ) from error
    return Compared(plant, now, compare(evidence.months), evidence.public)


def uses_us(firm: Firm) -> bool:
    return bool(team(firm))


def last_month_of(plant: Plant, now: datetime, *, to_a_user: bool) -> Comparison:
    """For a text of the operator's own."""
    compared = compare_plant(plant, now)
    month = compared.figures.month
    if not month.may_be_sent(to_a_user=to_a_user):
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("Last month's figures of %(plant)s cannot be sent. %(reason)s")
            % {"plant": plant.name, "reason": reason_text(month)},
            field="plant",
        )
    return compared.freeze(month)


_REASONS = {
    Reason.TWO_ORIGINS: gettext_lazy("Our forecasts began within this month."),
    Reason.NO_PLAN: gettext_lazy("There is no first KGÜP to compare with."),
    Reason.CLOCK: gettext_lazy("The hours of the production data do not match the sun."),
    Reason.STOPPED: gettext_lazy(
        "In more than 2% of the hours at least 10% of the installed capacity, or a part of "
        "unknown size, was stopped or limited."
    ),
    Reason.PLAN_CLOSER: gettext_lazy("The KGÜP was closer to the production than we were."),
    Reason.SMALL: gettext_lazy("The difference is only %(percent)s percent; it may be chance."),
    Reason.FEW_DAYS: gettext_lazy("The lead comes from only a few days."),
    Reason.NOT_LASTING: gettext_lazy(
        "Over the last 3 months or the longest period we were not ahead."
    ),
}
_GAPS = {
    LeftOut.NO_PRODUCTION: gettext_lazy("Production data is missing on %(gap)s of %(days)s days."),
    LeftOut.WRONG_READING: gettext_lazy(
        "Production readings are wrong on %(gap)s of %(days)s days."
    ),
    LeftOut.CLOCK: gettext_lazy(
        "Production hours do not match the sun on %(gap)s of %(days)s days."
    ),
    LeftOut.NO_PLAN: gettext_lazy("The first KGÜP is missing on %(gap)s of %(days)s days."),
    LeftOut.NO_FORECAST: gettext_lazy("Our forecast is missing on %(gap)s of %(days)s days."),
}


def reason_text(period: Period) -> str:
    if period.reason is None:
        return ""
    if period.reason == Reason.MISSING:
        cause, gap = period.largest_gap
        return str(_GAPS[cause]) % {"gap": gap, "days": period.days}
    text = str(_REASONS[period.reason])
    return text % {"percent": period.percent} if period.reason == Reason.SMALL else text


def drop_unused_comparisons(_cutoff: datetime, limit: int) -> int:
    """Those whose drafts were deleted or rewritten with another period."""
    used = OutreachMail.objects.filter(comparison=OuterRef("pk"))
    unused = Comparison.objects.filter(~Exists(used)).values("pk")[:limit]
    return Comparison.objects.filter(pk__in=unused).delete()[0]
