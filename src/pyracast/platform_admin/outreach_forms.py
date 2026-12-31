from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from django import forms
from django.core.exceptions import ValidationError
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from pyracast.accounts.addresses import plain_address
from pyracast.outreach.models import OutreachOutcome, OutreachRecipient, RegisterEventKind
from pyracast.outreach.operations import ContactCard, NewContact, Signature, When
from pyracast.outreach.wording import one_line, refuse_figures_and_verdicts
lazy from pyracast.outreach.offer_pdf import refuse_undrawable

if TYPE_CHECKING:
    from django_stubs_ext import StrPromise


class LineField(forms.CharField):
    """One line: a line break could start another mail header."""

    def to_python(self, value: Any) -> str | None:
        return one_line(super().to_python(value) or "")


class FirmForm(forms.Form):
    name = LineField(max_length=120, label=gettext_lazy("Company name"))


class ContactForm(forms.Form):
    address = forms.EmailField(max_length=254, label=gettext_lazy("Email address"))
    name = LineField(max_length=120, required=False, label=gettext_lazy("Full name (optional)"))
    domain_confirmed = forms.BooleanField(
        required=False, label=gettext_lazy("This address belongs to this company")
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Only an address unlike the company's others raises the question.
        self.asks_about_domain = False

    def clean_address(self) -> str:
        return plain_address(self.cleaned_data["address"].strip().lower())

    def entry(self) -> NewContact:
        data = self.cleaned_data
        return NewContact(
            address=data["address"],
            name=data.get("name") or "",
            domain_confirmed=bool(data.get("domain_confirmed")),
        )


def _day_field(label: StrPromise) -> forms.DateField:
    return forms.DateField(
        required=False,
        label=label,
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )


class ContactCardForm(forms.Form):
    name = LineField(max_length=120, required=False, label=gettext_lazy("Full name (optional)"))
    request = LineField(
        max_length=200,
        required=False,
        label=gettext_lazy("What did they ask us for?"),
        help_text=gettext_lazy("Leave it empty if we write first."),
    )
    requested_on = _day_field(gettext_lazy("When did they ask?"))
    source = LineField(
        max_length=120,
        required=False,
        label=gettext_lazy("Where did you get the address?"),
        help_text=gettext_lazy(
            "If you fill it in, the first email says: “Adresinizi … üzerinden aldık.”"  # noqa: RUF001 -- Turkish copy.
        ),
    )

    def card(self) -> ContactCard:
        return ContactCard(**self.cleaned_data)


class RegistrationForm(forms.Form):
    registered_on = _day_field(gettext_lazy("Registered on"))


class RegisterEventForm(forms.Form):
    address = forms.EmailField(max_length=254, widget=forms.HiddenInput)
    event = forms.ChoiceField(choices=RegisterEventKind.choices, widget=forms.HiddenInput)
    # The newest event the page showed for the address.
    seen = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    draft = forms.UUIDField(required=False, widget=forms.HiddenInput)
    note = LineField(max_length=300, required=False, label=gettext_lazy("Who asked, and when?"))


class TextForm(forms.Form):
    submission = forms.UUIDField(widget=forms.HiddenInput)
    subject = LineField(max_length=120, label=gettext_lazy("Subject"))
    message = forms.CharField(
        max_length=4000,
        widget=forms.Textarea(attrs={"rows": 13}),
        label=gettext_lazy("Text"),
        help_text=gettext_lazy("The greeting, your signature and address are added."),
    )

    def clean_subject(self) -> str:
        return self._without_figures("subject")

    def clean_message(self) -> str:
        message = self._without_figures("message").replace("\r\n", "\n")
        if "\n" not in message and message.endswith(","):  # Only the greeting.
            raise ValidationError(_("Write your text."))
        return message

    def _without_figures(self, field: str) -> str:
        text: str = self.cleaned_data[field]
        refuse_figures_and_verdicts(text)
        return text


class SeenForm(forms.Form):
    seen = forms.CharField(max_length=64, widget=forms.HiddenInput)


class SendForm(SeenForm):
    when = forms.ChoiceField(choices=[(when.value, when.name) for when in When])


def refusal_choices(recipients: Sequence[OutreachRecipient]) -> list[tuple[str, str]]:
    return [
        (str(row.pk), f"{row.name} ({row.address})" if row.name else row.address)
        for row in recipients
    ]


class OutcomeForm(forms.Form):
    outcome = forms.ChoiceField(
        required=False,
        choices=(
            ("", gettext_lazy("Nothing yet")),
            (OutreachOutcome.ANSWERED, gettext_lazy("They answered")),
            (OutreachOutcome.NOT_DELIVERED, gettext_lazy("It did not reach the address")),
            (OutreachOutcome.NO_MORE_MAIL, gettext_lazy("They want no more of these emails")),
        ),
        widget=forms.RadioSelect,
        label=gettext_lazy("What happened?"),
    )
    refused_recipients = forms.MultipleChoiceField(
        required=False,
        widget=forms.CheckboxSelectMultiple,
        label=gettext_lazy("Who does not want our emails?"),
    )
    note = forms.CharField(
        required=False,
        max_length=2000,
        widget=forms.Textarea(attrs={"rows": 3}),
        label=gettext_lazy("Note"),
        help_text=gettext_lazy("Only you see it."),
    )

    def __init__(
        self,
        *args: Any,
        recipients: Sequence[OutreachRecipient] = (),
        unrefused: Sequence[OutreachRecipient] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        valid = refusal_choices(recipients)
        pending = refusal_choices(recipients if unrefused is None else unrefused)
        field = self.fields["refused_recipients"]
        field.choices = valid  # type: ignore[attr-defined]
        field.widget.choices = pending
        self.asks_who_refused = len(valid) > 1 and bool(pending)

    def clean(self) -> dict[str, Any] | None:
        data = super().clean()
        if (
            self.asks_who_refused
            and self.cleaned_data.get("outcome") == OutreachOutcome.NO_MORE_MAIL
            and not self.cleaned_data.get("refused_recipients")
        ):
            self.add_error("refused_recipients", _("Choose who does not want our emails."))
        return data

    def refused_ids(self) -> list[int]:
        return [int(value) for value in self.cleaned_data.get("refused_recipients") or ()]


class RefusalWithdrawalForm(forms.Form):
    refused_at = forms.DateTimeField(widget=forms.HiddenInput)
    note = LineField(
        max_length=300,
        label=gettext_lazy("Who asked, and when?"),
        error_messages={"required": gettext_lazy("Write who asked us to write again and when.")},
    )


class SenderForm(forms.Form):
    name = LineField(max_length=80, label=gettext_lazy("Your name"))
    phone = LineField(
        max_length=30, label=gettext_lazy("Phone"), widget=forms.TextInput(attrs={"type": "tel"})
    )
    address = LineField(
        max_length=200,
        label=gettext_lazy("Address"),
        error_messages={
            "required": gettext_lazy(
                "The address is empty. The law asks for it in every promotional email; "
                "nothing can be sent without it."
            )
        },
    )
    trade_name = LineField(
        max_length=200,
        required=False,
        label=gettext_lazy("Trade name"),
        help_text=gettext_lazy("If you have one."),
    )
    registration_number = LineField(
        max_length=30,
        required=False,
        label=gettext_lazy("Tax or MERSİS number"),
        help_text=gettext_lazy("If you have one."),
    )

    def clean(self) -> dict[str, Any] | None:
        for field in ("name", "phone", "address", "trade_name", "registration_number"):
            text = self.cleaned_data.get(field, "")
            for check in (refuse_figures_and_verdicts, refuse_undrawable):
                try:
                    check(text)
                except ValidationError as refusal:
                    self.add_error(field, refusal)
        return super().clean()

    def signature(self) -> Signature:
        return Signature(**self.cleaned_data)
