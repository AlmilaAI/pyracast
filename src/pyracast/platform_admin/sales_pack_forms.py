from decimal import Decimal

from django import forms
from django.utils.translation import gettext_lazy as _

FORMAT_CHOICES = (
    ("html", _("Printable A4 (HTML)")),
    ("json", _("Structured data (JSON)")),
    ("xlsx", _("Excel workbook (XLSX)")),
)

YIELD_BASIS_CHOICES = (
    ("", "---------"),
    ("ac", _("AC capacity (MWe)")),
    ("dc", _("DC capacity (MWp)")),
)


class EvidencePackForm(forms.Form):
    month = forms.CharField(
        required=False,
        max_length=7,
        label=_("Month (YYYY-MM)"),
        help_text=_("Leave blank for the latest settled month."),
    )
    first_day = forms.DateField(required=False, label=_("From date (YYYY-MM-DD)"))
    last_day = forms.DateField(required=False, label=_("To date (YYYY-MM-DD)"))
    allow_provisional = forms.BooleanField(
        required=False,
        label=_("Allow provisional meter readings"),
    )
    final_confirmation_ref = forms.CharField(
        required=False,
        max_length=120,
        label=_("Final settlement confirmation reference"),
    )
    output_format = forms.ChoiceField(
        choices=FORMAT_CHOICES,
        initial="html",
        label=_("Format"),
    )


class TrialPackForm(forms.Form):
    annual_price_tl = forms.DecimalField(
        required=True,
        min_value=Decimal("0.01"),
        decimal_places=2,
        max_digits=14,
        label=_("Annual subscription price (TL)"),
    )
    vat_included = forms.BooleanField(required=False, label=_("Price includes VAT"))
    month = forms.CharField(
        required=False,
        max_length=7,
        label=_("Month (YYYY-MM)"),
        help_text=_("Leave blank for the latest settled month, or enter explicit dates."),
    )
    first_day = forms.DateField(required=False, label=_("From date (YYYY-MM-DD)"))
    last_day = forms.DateField(required=False, label=_("To date (YYYY-MM-DD)"))
    allow_annualized_period = forms.BooleanField(
        required=False,
        label=_("Annualize measured period if 12 settled months are unavailable"),
    )
    capacity_ac_mw_override = forms.DecimalField(
        required=False,
        min_value=Decimal("0.001"),
        decimal_places=3,
        max_digits=10,
        label=_("AC capacity override (MWe)"),
    )
    capacity_dc_mw_override = forms.DecimalField(
        required=False,
        min_value=Decimal("0.001"),
        decimal_places=3,
        max_digits=10,
        label=_("DC capacity override (MWp)"),
    )
    capacity_source_note = forms.CharField(
        required=False,
        max_length=160,
        label=_("Capacity source note"),
    )
    annual_yield_mwh_per_mw = forms.DecimalField(
        required=False,
        min_value=Decimal("0.01"),
        decimal_places=2,
        max_digits=10,
        label=_("Annual yield assumption (MWh/MW)"),
    )
    annual_yield_basis = forms.ChoiceField(
        required=False,
        choices=YIELD_BASIS_CHOICES,
        label=_("Yield basis"),
    )
    annual_yield_source = forms.CharField(
        required=False,
        max_length=160,
        label=_("Yield source"),
    )
    final_confirmation_ref = forms.CharField(
        required=False,
        max_length=120,
        label=_("Final settlement confirmation reference"),
        help_text=_(
            "From the review day on, check the readings against the final statement and enter its "
            "reference; the trial closes only then."
        ),
    )
    output_format = forms.ChoiceField(
        choices=FORMAT_CHOICES,
        initial="html",
        label=_("Format"),
    )
