from collections import Counter
from dataclasses import dataclass
from datetime import date
from time import monotonic

from django import forms
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy

from pyracast.accounts.authorization import require_platform_admin
from pyracast.eic import is_eic
from pyracast.epias import MAX_MARKET_ID, EpiasCall, EpiasClient, EpiasScheduleUnit
from pyracast.metering.client import get_epias_client
from pyracast.metering.market_admission import manual_request
from pyracast.metering.official_acquisition import Acquisition
from pyracast.metering.official_publications import OfficialPublications

MAX_CATALOG_OPTIONS = 100
CATALOG_SECONDS = 12


@dataclass(frozen=True, slots=True)
class ScheduleCatalog:
    organization_id: int
    effective_date: date
    units: tuple[EpiasScheduleUnit, ...]
    has_more: bool


def _catalog_options(
    units: tuple[EpiasScheduleUnit, ...], selector: int | str | None
) -> list[EpiasScheduleUnit]:
    counts = Counter(unit.eic for unit in units)
    return sorted(
        (
            unit
            for unit in units
            if unit.eic is not None
            and is_eic(unit.eic)
            and counts[unit.eic] == 1
            and (unit.name is None or len(unit.name) <= 300)
            and (selector is None or selector in (unit.id, unit.eic))
        ),
        key=lambda unit: unit.id,
    )


def _read_catalog(
    organization_id: int,
    effective_date: date,
    selector: int | str | None,
    *,
    actor_id: int,
    client: EpiasClient | None,
) -> ScheduleCatalog:
    with manual_request(actor_id) as (token, clock):
        provider = OfficialPublications(
            client or get_epias_client(),
            Acquisition(clock, token, repair=True),
            "console",
            may_be_empty=frozenset({EpiasCall.UNITS_BY_ORG}),
        )
        units = provider.schedule_units(
            organization_id, effective_date, deadline=monotonic() + CATALOG_SECONDS
        )
    options = _catalog_options(units, selector)
    return ScheduleCatalog(
        organization_id,
        effective_date,
        tuple(options[:MAX_CATALOG_OPTIONS]),
        len(options) > MAX_CATALOG_OPTIONS,
    )


class ScheduleCatalogForm(forms.Form):
    organization_id = forms.IntegerField(
        min_value=1,
        max_value=MAX_MARKET_ID,
        label=gettext_lazy("EPİAŞ organization ID"),
    )
    effective_date = forms.DateField(
        label=gettext_lazy("Catalog date"),
        input_formats=("%Y-%m-%d",),
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    unit = forms.CharField(
        label=gettext_lazy("UEVÇB ID or EIC"),
        help_text=gettext_lazy("Leave empty to list market units for this organization."),
        max_length=19,
        required=False,
    )

    def clean_effective_date(self) -> date:
        effective_date: date = self.cleaned_data["effective_date"]
        if effective_date == date.max:
            raise ValidationError(gettext_lazy("Choose a valid catalog date."))
        return effective_date

    def clean_unit(self) -> int | str | None:
        supplied = self.cleaned_data["unit"].upper()
        if not supplied:
            return None
        if supplied.isascii() and supplied.isdecimal():
            identifier = int(supplied)
            if 1 <= identifier <= MAX_MARKET_ID:
                return identifier
        elif is_eic(supplied):
            return str(supplied)
        raise ValidationError(gettext_lazy("Enter the exact numeric UEVÇB ID or its full EIC."))

    def lookup(self, *, actor: User, client: EpiasClient | None = None) -> ScheduleCatalog:
        require_platform_admin(actor)
        if not self.is_valid():
            raise ValueError("A valid market catalog request is required")
        organization_id: int = self.cleaned_data["organization_id"]
        effective_date: date = self.cleaned_data["effective_date"]
        selector: str | int | None = self.cleaned_data["unit"]
        return _read_catalog(
            organization_id, effective_date, selector, actor_id=actor.pk, client=client
        )
