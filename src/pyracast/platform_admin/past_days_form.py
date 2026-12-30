from datetime import date
from typing import Any

from django import forms
from django.utils import formats
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext

from pyracast.method_forecasts import retrospective as selections
from pyracast.method_forecasts.retrospective import Period

DATE_FORMAT = "j M Y"


class PastDaysForm(forms.Form):
    """A range of days inside `period`."""

    first_day = forms.DateField(
        label=gettext_lazy("First day"),
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
        input_formats=["%Y-%m-%d"],
    )
    last_day = forms.DateField(
        label=gettext_lazy("Last day"),
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
        input_formats=["%Y-%m-%d"],
    )

    def __init__(self, data: Any = None, *, period: Period, **options: Any) -> None:
        super().__init__(data, **options)
        self.period = period
        attrs = {"min": period.first.isoformat(), "max": period.last.isoformat()}
        for name in ("first_day", "last_day"):
            self.fields[name].widget.attrs.update(attrs)

    def clean(self) -> dict[str, Any]:
        values = self.cleaned_data
        for name in ("first_day", "last_day"):
            day: date | None = values.get(name)
            if day is not None and not self.period.first <= day <= self.period.last:
                self.add_error(
                    name,
                    _("Choose a day between %(first)s and %(last)s.")
                    % {
                        "first": formats.date_format(self.period.first, DATE_FORMAT),
                        "last": formats.date_format(self.period.last, DATE_FORMAT),
                    },
                )
        first, last = values.get("first_day"), values.get("last_day")
        if first is not None and last is not None:
            if first > last:
                self.add_error("last_day", _("The last day must not be before the first day."))
            elif (last - first).days + 1 > selections.MAX_UNITS:
                self.add_error(
                    "last_day",
                    ngettext(
                        "Choose up to %(days)s day.",
                        "Choose up to %(days)s days.",
                        selections.MAX_UNITS,
                    )
                    % {"days": selections.MAX_UNITS},
                )
        return values
