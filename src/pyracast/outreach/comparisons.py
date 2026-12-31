import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import cast

from django.db import OperationalError
from django.db.models import Exists, OuterRef, QuerySet
from django.utils.formats import date_format
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext

from pyracast.errors import DomainError, ErrorCode
from pyracast.method_forecasts.deleted_days import deleted_since
from pyracast.outreach.comparison_table import comparison_table, table_name
from pyracast.outreach.evidence import deleted_from_the_record, read_evidence, record_start
from pyracast.outreach.figures import Figures, LeftOut, Period, Reason, compare
from pyracast.outreach.models import COMMITTED, Comparison, OutreachMail
from pyracast.outreach.people import Addressee, Firm, NotWritten, has_company_to, not_written, team
from pyracast.outreach.statement import Statement, shown_periods, write_statement
from pyracast.plants.models import Plant


def every_comparable_plant() -> QuerySet[Plant]:
    return (
        Plant.objects.active()
        .filter(current_configuration__isnull=False)
        .select_related("region__tenant", "current_configuration")
    )


def comparable_plants(firm: Firm) -> QuerySet[Plant]:
    if firm.tenant_id is None:
        return Plant.objects.none()
    plants = every_comparable_plant().filter(region__tenant_id=firm.tenant_id)
    return plants.order_by("name", "pk")


@dataclass(frozen=True, slots=True)
class Compared:
    """One plant's closed months, read and judged once."""

    plant: Plant
    read_at: datetime
    figures: Figures
    public: bool

    def seen(self, periods: Sequence[Period]) -> str:
        """Names exactly what a mail about each period says, so nobody sends what he did not see."""
        shown = [
            (*period.span, period.reason, self._statement(period) if period.counted else None)
            for period in periods
        ]
        return hashlib.sha256(repr((self.plant.pk, self.public, shown)).encode()).hexdigest()

    @property
    def restriction(self) -> str:
        if self.public:
            return ""
        return _("This plant's production is not public. Only people of the team may get it.")

    def readers(self, addressees: Sequence[Addressee]) -> tuple[list[Addressee], list[NotWritten]]:
        """Of one firm: production nobody else can read stays in the team of its plant (also in Cc
        and Bcc, and never to our own addresses). Never silently promotes Cc/Bcc to To."""
        if self.public:
            return list(addressees), []
        outside = [item for item in addressees if not item.person.is_team_member]
        if not outside:
            return list(addressees), []
        kept = [item for item in addressees if item.person.is_team_member]
        if not has_company_to(kept):
            return [], [not_written([item.person for item in addressees], self.restriction)]
        return kept, [not_written([item.person for item in outside], self.restriction)]

    def _statement(self, period: Period) -> Statement:
        return write_statement(self.plant.name, period, self.figures.longest, public=self.public)

    def freeze(self, period: Period) -> Comparison:
        """Not saved yet: the mail that shows it saves it."""
        shown = shown_periods(period, self.figures.longest)
        return Comparison(
            plant=self.plant,
            plant_name=self.plant.name,
            first_month=period.first,
            last_month=period.last,
            public=self.public,
            statement=self._statement(period),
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
    return Compared(plant, now, compare(evidence.months, evidence.deleted), evidence.public)


def lost_a_day(comparison: Comparison) -> bool:
    """Whether forecasts under a stored comparison were deleted: its figures then speak of a record
<<<<<<< HEAD
    that nobody can look up any more."""
    if comparison.plant_id is None:
        return False
    plant, compared_at = comparison.plant_id, comparison.created_at
=======
    that nobody can look up any more. Call it once `belongs_to` found the plant."""
    plant, compared_at = cast(int, comparison.plant_id), comparison.created_at
>>>>>>> origin/main
    return deleted_since(plant, record_start(compared_at), compared_at) or bool(
        deleted_from_the_record(plant, compared_at)
    )


def committed_mails(plant: Plant | None, first: date, last: date) -> QuerySet[OutreachMail]:
    """What left, or is planned, about this period of the plant."""
    return OutreachMail.objects.filter(
        copy_of=None,
        status__in=COMMITTED,
        comparison__plant=plant,
        comparison__first_month=first,
        comparison__last_month=last,
    )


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
    Reason.NO_PLAN: gettext_lazy("There is no KGÜP (production plan) to compare with."),
    Reason.CLOCK: gettext_lazy("The hours of the production data do not match the sun."),
    Reason.STOPPED: gettext_lazy(
        "In more than 2% of the hours at least 10% of the installed capacity, or a part of "
        "unknown size, was stopped or limited."
    ),
    Reason.PLAN_CLOSER: gettext_lazy("The KGÜP was closer to the production than we were."),
    Reason.SMALL: gettext_lazy("There is no clear difference in this period."),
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
    LeftOut.NO_PLAN: gettext_lazy("KGÜP (production plan) is missing on %(gap)s of %(days)s days."),
    LeftOut.NO_FORECAST: gettext_lazy("Our forecast is missing on %(gap)s of %(days)s days."),
}


def reason_text(period: Period) -> str:
    if period.reason is None:
        return ""
    if period.reason == Reason.MISSING:
        cause, gap = period.largest_gap
        return str(_GAPS[cause]) % {"gap": gap, "days": period.days}
    if period.reason == Reason.DELETED:
        count = len(period.deleted)
        return ngettext(
            "Forecasts of %(count)s day were deleted, the last one of %(day)s. The days that "
            "are left do not show our real error.",
            "Forecasts of %(count)s days were deleted, the last one of %(day)s. The days that "
            "are left do not show our real error.",
            count,
        ) % {"count": count, "day": date_format(period.deleted[-1], "j F Y")}
    return str(_REASONS[period.reason])


def drop_unused_comparisons(_cutoff: datetime, limit: int) -> int:
    """Those whose drafts were deleted or rewritten with another period."""
    used = OutreachMail.objects.filter(comparison=OuterRef("pk"))
    unused = Comparison.objects.filter(~Exists(used)).values("pk")[:limit]
    return Comparison.objects.filter(pk__in=unused).delete()[0]
