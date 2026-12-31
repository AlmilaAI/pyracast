import re
from datetime import date
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit

from django import forms
from django.core.exceptions import ValidationError
from django.utils.formats import number_format
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from pyracast.market_rules.catalog import RULES, Rule
from pyracast.market_rules.models import MarketDecision
from pyracast.market_rules.register import Entry

GROUPS = {
    "imbalance": gettext_lazy("Imbalance"),
    "kupst": gettext_lazy("Deviation charge"),
    "grid": gettext_lazy("Grid fee of licensed producers"),
}
FORMULAS = {
    "stepped": gettext_lazy("With threshold and ceiling increase"),
    "plain": gettext_lazy("Without threshold or ceiling increase"),
}


def group_of(code: str) -> str:
    prefix = code.partition(".")[0]
    return prefix if prefix in GROUPS else "imbalance"


def display(code: str, entry: Entry | None) -> str:
    if entry is None:
        return "—"
    value = entry.values[code]
    if value is None:
        return _("Ends")
    if isinstance(value, str):
        return str(FORMULAS[value])
    unit = RULES[code].unit
    if unit == "ratio":
        return "%" + number_format((value * 100).normalize(), force_grouping=True)
    text = number_format(value.normalize(), force_grouping=True)
    if unit == "minutes":
        return text + " " + _("minutes")
    return text if unit == "count" else text + " " + unit


class RateField(forms.CharField):
    def __init__(self, rule: Rule) -> None:
        self.rule = rule
        super().__init__(
            required=False,
            label=_(rule.title),
            max_length=16,
            widget=forms.TextInput(attrs={"inputmode": "decimal", "autocomplete": "off"}),
        )

    def clean(self, value: Any) -> Decimal | None:
        text = super().clean(value)
        if not text:
            return None
        places = {"ratio": 4, "TL/MWh": 6}.get(self.rule.unit, 0)
        if not re.fullmatch(r"[0-9]+(?:,[0-9]+)?", text) or len(text.partition(",")[2]) > places:
            raise ValidationError(
                _("Write decimals with a comma, as in 4,5, at most %(places)s places.")
                if places
                else _("Enter a whole number."),
                params={"places": places},
            )
        amount = Decimal(text.replace(",", "."))
        if not self.rule.minimum <= amount <= self.rule.maximum:
            raise ValidationError(
                _("Enter a value between %(low)s and %(high)s."),
                params={"low": self.rule.minimum, "high": self.rule.maximum},
            )
        return amount / 100 if self.rule.unit == "ratio" else amount


class OfficialSourceField(forms.URLField):
    def clean(self, value: Any) -> str:
        url = str(super().clean(value))
        if not str(value).strip().lower().startswith("https://"):
            raise ValidationError(_("Enter a valid URL."))
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.netloc.lower().removeprefix("www.")
            not in {"resmigazete.gov.tr", "epdk.gov.tr", "epias.com.tr"}
            or parsed.path in {"", "/"}
        ):
            raise ValidationError(
                _("Paste an HTTPS decision link from the Official Gazette, EPDK or EPİAŞ.")
            )
        return url


class DecisionForm(forms.Form):
    revision = forms.IntegerField(widget=forms.HiddenInput)
    first_day = forms.DateField(
        label=gettext_lazy("First day"),
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    title = forms.CharField(label=gettext_lazy("Decision title and number"), max_length=240)
    gazette_url = OfficialSourceField(label=gettext_lazy("Official source link"), max_length=500)
    article = forms.CharField(label=gettext_lazy("Article"), max_length=200)
    final = forms.ChoiceField(
        label=gettext_lazy("Is it final?"),
        choices=[("yes", gettext_lazy("Yes")), ("no", gettext_lazy("Not final"))],
    )
    note = forms.CharField(label=gettext_lazy("Note (optional)"), max_length=500, required=False)

    def __init__(self, group: str, current: dict[str, Entry], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        if self.initial.get("title"):
            self.fields["title"].widget = forms.Textarea(attrs={"rows": 3})
            self.fields["gazette_url"].widget = forms.Textarea(
                attrs={"rows": 3, "inputmode": "url"}
            )
        self.rows = []
        self.values: dict[str, Decimal | str | None] = {}
        for code, rule in RULES.items():
            if group_of(code) != group:
                continue
            self.fields[code] = (
                forms.ChoiceField(
                    required=False, label=_(rule.title), choices=[("", "—"), *FORMULAS.items()]
                )
                if rule.unit == "choice"
                else RateField(rule)
            )
            self.fields["end_" + code] = forms.BooleanField(
                required=False,
                label=_("End this rate"),
                widget=forms.CheckboxInput(
                    attrs={"aria-label": f"{_('End this rate')}: {_(rule.title)}"}
                ),
            )
            unit = {"ratio": "%", "choice": "", "count": _("entries"), "minutes": _("minutes")}.get(
                rule.unit, rule.unit
            )
            self.rows.append(
                (code, self[code], unit, display(code, current.get(code)), self["end_" + code])
            )

    def clean(self) -> dict[str, Any]:
        data = super().clean() or {}
        for code, *_row in self.rows:
            value = data.get(code)
            if data.get("end_" + code):
                self.values[code] = None
                if value not in (None, ""):
                    self.add_error(code, _("Either enter a value or end this rate."))
            elif value not in (None, ""):
                self.values[code] = value
        if not self.values and not self.errors:
            raise ValidationError(_("Enter at least one change."))
        return data

    def proposal(self, operator: int, today: date) -> Entry:
        data = self.cleaned_data
        return Entry(
            MarketDecision(
                first_day=data["first_day"],
                title=data["title"],
                gazette_url=data["gazette_url"],
                article=data["article"],
                is_final=data["final"] == "yes",
                note=data["note"],
                recorded_by_id=operator,
                read_on=today,
            ),
            self.values,
        )
