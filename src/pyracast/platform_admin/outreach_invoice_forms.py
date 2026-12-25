from datetime import date
from typing import Any

from django import forms
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from pyracast.outreach.invoice_operations import InvoiceFacts, Payment
from pyracast.outreach.invoices import PAYMENT_TIME
from pyracast.platform_admin.outreach_forms import LineField
from pyracast.platform_admin.outreach_offer_forms import (
    OfferConfirmationForm,
    OfferNoteForm,
    day_field,
)


class _InvoiceNoteForm(OfferConfirmationForm, OfferNoteForm):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fields["note"].label = _("Note on the invoice")


class InvoiceForm(_InvoiceNoteForm):
    number = LineField(max_length=30, label=gettext_lazy("Invoice number"))
    issued_on = day_field(gettext_lazy("Invoice date"))
    due_on = day_field(
        gettext_lazy("Due day"),
        gettext_lazy("30 days, or the payment day the company named."),
    )
    order_number = LineField(
        required=False,
        max_length=60,
        label=gettext_lazy("The company's order number"),
        help_text=gettext_lazy("Optional. It stands on the invoice if they asked for it."),
    )

    field_order = ("revision", "number", "issued_on", "due_on", "order_number", "note")

    def __init__(self, data: Any = None, *, revision: int) -> None:
        today = timezone.localdate()
        initial = {"revision": revision, "issued_on": today, "due_on": today + PAYMENT_TIME}
        super().__init__(data, initial=initial, prefix="invoice")

    def clean(self) -> dict[str, Any] | None:
        data = super().clean()
        issued, due = self.cleaned_data.get("issued_on"), self.cleaned_data.get("due_on")
        if issued and due and due < issued:
            self.add_error("due_on", _("The due day does not come before the invoice."))
        return data

    def facts(self) -> InvoiceFacts:
        data = self.cleaned_data
        return InvoiceFacts(
            number=data["number"],
            issued_on=data["issued_on"],
            due_on=data["due_on"],
            order_number=data["order_number"],
            note=data["note"],
        )


class PaymentForm(_InvoiceNoteForm):
    paid_on = day_field(gettext_lazy("Paid on"), required=False)
    promised_on = day_field(gettext_lazy("They will pay by"), required=False)

    field_order = ("revision", "paid_on", "promised_on", "note")

    def __init__(self, data: Any = None, *, revision: int, **recorded: date | str | None) -> None:
        super().__init__(data, initial={"revision": revision, **recorded}, prefix="payment")
        self.fields["note"].help_text = _("If they paid too little, write the difference here.")

    def clean_paid_on(self) -> date | None:
        paid_on: date | None = self.cleaned_data["paid_on"]
        if paid_on and paid_on > timezone.localdate():
            raise forms.ValidationError(_("This day has not come yet."))
        return paid_on

    def payment(self) -> Payment:
        data = self.cleaned_data
        return Payment(data["paid_on"], data["promised_on"], data["note"])
