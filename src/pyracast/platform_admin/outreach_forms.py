from collections.abc import Sequence
from typing import Any

from django import forms
from django.core.exceptions import ValidationError
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from pyracast.accounts.addresses import plain_address
from pyracast.outreach.models import ContactReason, OutreachOutcome, OutreachRecipient
from pyracast.outreach.operations import NewContact, Signature, When
from pyracast.outreach.wording import one_line, refuse_figures_and_verdicts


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
    reason = forms.ChoiceField(
        required=False,
        choices=(
            ("", gettext_lazy("Not stated")),
            (ContactReason.ASKED, gettext_lazy("They asked us to write")),
            (
                ContactReason.GENERAL_ADDRESS,
                gettext_lazy("The company's general address, such as info@, not a person's name"),
            ),
        ),
        widget=forms.RadioSelect,
        label=gettext_lazy("Why do we write to this address?"),
    )
    request = LineField(
        max_length=200,
        required=False,
        label=gettext_lazy("What did they ask, and when?"),
        help_text=gettext_lazy("Needed if they asked us to write."),
    )
    source = LineField(
        max_length=120,
        required=False,
        label=gettext_lazy("Where did you get the address?"),
        help_text=gettext_lazy(
            "If you fill it in, the first email says: “Adresinizi … üzerinden aldık.”"  # noqa: RUF001 -- Turkish copy.
        ),
    )

    def __init__(self, *args: Any, firms: Sequence[str] = (), **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fields["company"] = forms.TypedChoiceField(
            choices=[*enumerate(firms)],
            coerce=int,
            required=len(firms) > 1,
            label=gettext_lazy("Company"),
        )
        # Only an address unlike the company's others raises the question.
        self.asks_about_domain = False

    def clean_address(self) -> str:
        return plain_address(self.cleaned_data["address"].strip().lower())

    def clean_source(self) -> str:
        source: str = self.cleaned_data["source"]
        refuse_figures_and_verdicts(source)
        return source

    def clean(self) -> dict[str, Any] | None:
        data = super().clean()
        if self.cleaned_data.get("reason") == ContactReason.ASKED and not self.cleaned_data.get(
            "request"
        ):
            self.add_error("request", _("Write what they asked and when."))
        return data

    def entry(self) -> NewContact:
        data = self.cleaned_data
        raw_reason: str = data.get("reason") or ""
        return NewContact(
            address=data["address"],
            name=data.get("name") or "",
            reason=ContactReason(raw_reason) if raw_reason else "",
            request=data.get("request") or "",
            source=data.get("source") or "",
            domain_confirmed=bool(data.get("domain_confirmed")),
        )


class TextForm(forms.Form):
    submission = forms.UUIDField(widget=forms.HiddenInput)
    subject = LineField(max_length=120, label=gettext_lazy("Subject"))
    message = forms.CharField(
        max_length=4000,
        widget=forms.Textarea(attrs={"rows": 13}),
        label=gettext_lazy("Text"),
        help_text=gettext_lazy("Your signature and address are added."),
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
        self, *args: Any, recipients: Sequence[OutreachRecipient] = (), **kwargs: Any
    ) -> None:
        super().__init__(*args, **kwargs)
        choices = refusal_choices(recipients)
        self.fields["refused_recipients"].choices = choices  # type: ignore[attr-defined]
        self.asks_who_refused = len(choices) > 1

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
    registration_number = LineField(
        max_length=30,
        required=False,
        label=gettext_lazy("Tax or MERSİS number"),
        help_text=gettext_lazy("If you have one."),
    )

    def clean(self) -> dict[str, Any] | None:
        for field in ("name", "phone", "address", "registration_number"):
            try:
                refuse_figures_and_verdicts(self.cleaned_data.get(field, ""))
            except ValidationError as refusal:
                self.add_error(field, refusal)
        return super().clean()

    def signature(self) -> Signature:
        return Signature(**self.cleaned_data)
