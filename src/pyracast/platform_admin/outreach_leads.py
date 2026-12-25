"""Which company first: every plant's own comparison, before anybody there is chosen."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from functools import partial
from typing import TYPE_CHECKING

from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.formats import number_format
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET

from pyracast.errors import DomainError
from pyracast.outreach import departure
from pyracast.outreach.comparisons import compare_plant, uses_us
from pyracast.outreach.evidence import next_to_close
from pyracast.outreach.figures import Origin
from pyracast.outreach.leads import (
    leading_period,
    plants_of_companies,
    plants_to_call_about,
    silent_companies,
)
from pyracast.outreach.people import Firm
from pyracast.outreach.statement import month_name, shown_errors
from pyracast.plants.capacity import in_force, plant_capacity
from pyracast.plants.models import Plant
from pyracast.platform_admin.outreach import SECTION, Pages, firm_response, plant_field
from pyracast.platform_admin.outreach_comparison import PeriodRow, period_rows

if TYPE_CHECKING:
    from pyracast.platform_admin.site import PlatformAdminSite


@dataclass(frozen=True)
class LeadRow(PeriodRow):
    """The period that speaks for us, or the last month with the reason why none does."""

    restriction: str

    @property
    def reason(self) -> str:
        return super().reason or self.restriction

    @property
    def lead(self) -> Decimal:
        """In MWh for each hour, of the two errors as they are shown."""
        plan, ours = shown_errors(self.period)
        return plan - ours

    @property
    def headline(self) -> str:
        return _("%(lead)s MWh less error") % {"lead": number_format(self.lead)}

    @property
    def origin(self) -> str:
        if self.period.origin == Origin.ISSUED:
            return _("Forecasts issued in advance")
        return _("Forecasts calculated afterwards")


def _firm(plant: Plant) -> Firm:
    return Firm(plant.region.tenant.name, plant.region.tenant_id)


def _lead_row(plant: Plant, now: datetime) -> LeadRow:
    compared = compare_plant(plant, now)
    period = leading_period(compared.figures)
    return LeadRow(
        "",
        period or compared.figures.month,
        sendable=period is not None and compared.public,
        restriction=compared.restriction,
    )


@require_GET
def plants(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    """Opens at once: the page then reads one plant after the other, about a second each."""
    next_month, closes_on = next_to_close(departure.local(timezone.now()).date())
    return site.workspace_response(
        request,
        SECTION,
        _("Which company first?"),
        {
            "plants": list(plants_to_call_about()),
            "silent": silent_companies(),
            "next_month": month_name(next_month),
            "closes_on": closes_on,
        },
        template="email_plants",
    )


@require_GET
def plant_figures(request: HttpRequest, plant_id: int) -> HttpResponse:
    plant, now = get_object_or_404(plants_of_companies(), pk=plant_id), timezone.now()
    context: dict[str, object] = {
        "plant": plant,
        "capacity": in_force(plant_capacity(plant)[1], departure.local(now).date()),
        "uses_us": uses_us(_firm(plant)),
    }
    try:
        context["row"] = _lead_row(plant, now)
    except DomainError as refusal:
        context["refusal"] = " ".join(refusal.messages)
    return render(request, "admin/workspace/email_plant.html", context)


@require_GET
def plant_page(request: HttpRequest, plant_id: int, *, site: PlatformAdminSite) -> HttpResponse:
    plant = get_object_or_404(plants_of_companies(), pk=plant_id)
    firm, compared = _firm(plant), None
    try:
        compared = compare_plant(plant, timezone.now())
        notice = compared.restriction
    except DomainError as refusal:
        notice = " ".join(refusal.messages)
    rows = period_rows(compared, to_a_user=uses_us(firm))
    return firm_response(
        request,
        firm,
        site=site,
        plant=plant,
        plant_field=plant_field(firm),
        rows=rows,
        notice=notice,
    )


def pages(site: PlatformAdminSite) -> Pages:
    plant = "emails/plants/<int:plant_id>/"
    return (
        ("emails/plants/", partial(plants, site=site), "workspace_email_plants"),
        (plant, partial(plant_page, site=site), "workspace_email_plant"),
        (f"{plant}figures/", plant_figures, "workspace_email_plant_figures"),
    )
