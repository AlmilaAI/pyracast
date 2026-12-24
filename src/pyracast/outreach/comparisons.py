import hashlib
from dataclasses import dataclass
from datetime import datetime

from django.db import OperationalError
from django.db.models import Exists, OuterRef, QuerySet
from django.utils.translation import gettext as _

from pyracast.errors import DomainError, ErrorCode
from pyracast.outreach.comparison_table import comparison_table, table_name
from pyracast.outreach.evidence import read_evidence
from pyracast.outreach.figures import Figures, LeftOut, Period, Reason, compare
from pyracast.outreach.models import Comparison, OutreachMail
from pyracast.outreach.people import Firm, team
from pyracast.outreach.statement import write_statement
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
    figures: Figures | None
    public: bool

    @property
    def seen(self) -> str:
        """Names exactly these figures, so nobody sends others than the ones looked at."""
        periods = self.figures.offered if self.figures else ()
        shown = [
            (period.first, period.last, period.reason, period.errors, len(period.counted))
            for period in periods
        ]
        return hashlib.sha256(repr((self.plant.pk, self.public, shown)).encode()).hexdigest()

    def freeze(self, period: Period) -> Comparison:
        """Not saved yet: the mail that shows it saves it."""
        if self.figures is None:
            raise ValueError("Without a closed month there is nothing to compare.")
        longest = self.figures.longest
        statement = write_statement(period, longest, public=self.public)
        shown = [period] if len(statement["blocks"]) == 1 else [period, longest]
        return Comparison(
            plant=self.plant,
            plant_name=self.plant.name,
            first_month=period.first,
            last_month=period.last,
            public=self.public,
            statement=statement,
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
    figures = compare(evidence.months) if evidence.months else None
    return Compared(plant, now, figures, evidence.public)


def uses_us(firm: Firm) -> bool:
    return bool(team(firm))


def last_month_of(plant: Plant, now: datetime, *, to_a_user: bool) -> Comparison:
    """For a text of the operator's own."""
    compared = compare_plant(plant, now)
    month = compared.figures.month if compared.figures else None
    if month is None or not month.may_be_sent(to_a_user=to_a_user):
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("Last month's figures of %(plant)s cannot be sent. %(reason)s")
            % {"plant": plant.name, "reason": reason_text(month) if month else ""},
            field="plant",
        )
    return compared.freeze(month)


def reason_text(period: Period) -> str:
    match period.reason:
        case None:
            return ""
        case Reason.TWO_ORIGINS:
            return _("Our forecasts began within this month.")
        case Reason.NO_PLAN:
            return _("There is no first KGÜP to compare with.")
        case Reason.CLOCK:
            return _("The hours of the production data do not match the sun.")
        case Reason.MISSING:
            return _gap_text(period)
        case Reason.STOPPED:
            return _("The plant was stopped or limited in more than 2% of the hours.")
        case Reason.PLAN_CLOSER:
            return _("The KGÜP was closer to the production than we were.")
        case Reason.SMALL:
            return _("The difference is only %(percent)s percent; it may be chance.") % {
                "percent": period.percent
            }
        case Reason.FEW_DAYS:
            return _("The lead comes from only a few days.")
        case Reason.NOT_LASTING:
            return _("Over the last 3 months or the longest period we were not ahead.")


def _gap_text(period: Period) -> str:
    gap = period.largest_gap
    if gap is None:
        return ""
    cause, days = gap
    texts = {
        LeftOut.NO_PRODUCTION: _("Production data is missing on %(gap)s of %(days)s days."),
        LeftOut.WRONG_READING: _("Production readings are wrong on %(gap)s of %(days)s days."),
        LeftOut.CLOCK: _("Production hours do not match the sun on %(gap)s of %(days)s days."),
        LeftOut.NO_PLAN: _("The first KGÜP is missing on %(gap)s of %(days)s days."),
        LeftOut.NO_FORECAST: _("Our forecast is missing on %(gap)s of %(days)s days."),
    }
    return texts[cause] % {"gap": days, "days": period.days}


def drop_unused_comparisons(_cutoff: datetime, limit: int) -> int:
    """Those whose drafts were deleted or rewritten with another period."""
    used = OutreachMail.objects.filter(comparison=OuterRef("pk"))
    unused = Comparison.objects.filter(~Exists(used)).values("pk")[:limit]
    return Comparison.objects.filter(pk__in=unused).delete()[0]
