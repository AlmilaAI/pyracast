import re
from collections.abc import Sequence
from datetime import date, timedelta
from decimal import Decimal
from functools import partial
from typing import TYPE_CHECKING, Any, cast

from django import forms
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.functional import lazy
from django.utils.html import format_html
from django.utils.safestring import SafeString
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from pyracast.outreach import mailbox
from pyracast.outreach.last_mail import on_trial
from pyracast.outreach.models import OutreachRecipient, SenderDetails
from pyracast.outreach.offer_document import lira
from pyracast.outreach.offer_operations import (
    Acceptance,
    EarlyEnd,
    OfferAnswer,
    OfferTerms,
    plants_of,
)
from pyracast.outreach.people import Firm
from pyracast.outreach.wording import readable, refuse_figures_and_verdicts
from pyracast.plants.models import Plant
from pyracast.platform_admin.outreach_forms import LineField, SendForm, refusal_choices
lazy from pyracast.outreach.offer_pdf import refuse_undrawable

if TYPE_CHECKING:
    PlantChoice = forms.ModelChoiceField[Plant]
else:
    PlantChoice = forms.ModelChoiceField

LOWEST_PRICE, HIGHEST_PRICE = Decimal(100), Decimal("9999999.99")
LONGEST_PERIOD = timedelta(days=3 * 366)
LONGEST_VALIDITY = timedelta(days=184)
# Three digits after a separator are thousands and two are kuruş, in Turkish and in English.
_PRICE = re.compile(
    r"(?P<whole>\d{1,3}(?P<group>[.,])\d{3}(?:(?P=group)\d{3})*|\d+)"
    r"(?:(?!(?P=group))[.,](?P<cents>\d{2}))?"
)
_NUMBER_OR_MONEY = re.compile(r"\d[\d.,:]*|\b(?:TL|TRY|lira\w*)\b|₺", re.IGNORECASE)


_with_hint = lazy(
    partial(
        format_html, '<span class="cell"><span>{}</span><span class="row-meta">{}</span></span>'
    ),
    SafeString,
)


class LiraField(forms.Field):
    widget = forms.TextInput(attrs={"inputmode": "decimal", "maxlength": 20})

    def to_python(self, value: Any) -> Decimal | None:
        text = "".join(str(value or "").split()).removesuffix("TL")
        if not text:
            return None
        if (found := _PRICE.fullmatch(text)) is None:
            raise ValidationError(_("Write the price like 84.000 or 84.000,50."), code="invalid")
        price = Decimal(f"{re.sub(r'[.,]', '', found['whole'])}.{found['cents'] or '00'}")
        if not LOWEST_PRICE <= price <= HIGHEST_PRICE:
            raise ValidationError(
                _("The price is between %(lowest)s and %(highest)s."),
                code="range",
                params={"lowest": lira(LOWEST_PRICE), "highest": lira(HIGHEST_PRICE)},
            )
        return price


class PlantField(PlantChoice):
    def label_from_instance(self, plant: Plant) -> str:
        return plant.name


def day_field(label: Any, help_text: Any = "", *, required: bool = True) -> forms.DateField:
    return forms.DateField(
        label=label,
        required=required,
        help_text=help_text,
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )


class OfferForm(forms.Form):
    submission = forms.UUIDField(widget=forms.HiddenInput)
    plant = PlantField(queryset=Plant.objects.none(), label=gettext_lazy("Plant"))
    plant_name = LineField(max_length=200, label=gettext_lazy("Plant"))
    legal_name = LineField(max_length=200, label=gettext_lazy("The company's full legal name"))
    price = LiraField(label=gettext_lazy("Price of the period without VAT (TL)"))
    starts_on = day_field(gettext_lazy("Start"))
    ends_on = day_field(gettext_lazy("End"))
    valid_until = day_field(
        gettext_lazy("Until when is the offer valid?"),
        gettext_lazy("You cannot withdraw the offer before this day."),
    )
    opening = LineField(
        required=False,
        max_length=300,
        widget=forms.Textarea(attrs={"rows": 2}),
        label=gettext_lazy("A sentence of your own"),
        help_text=gettext_lazy(
            "Optional. It takes no digits, prices, percentages or words on who was closer. It "
            "stands before the offer in the email."
        ),
    )

    def __init__(
        self,
        firm: Firm,
        *args: Any,
        sender: SenderDetails | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._sender = sender
        if firm.tenant_id is None:
            del self.fields["plant"]
        else:
            del self.fields["plant_name"]
            cast(PlantField, self.fields["plant"]).queryset = plants_of(firm.tenant_id)

    def clean_opening(self) -> str:
        opening: str = self.cleaned_data["opening"]
        if found := _NUMBER_OR_MONEY.search(readable(opening)):
            raise ValidationError(
                _("“%(word)s” cannot stand here. Write this sentence without numbers and prices."),
                code="number",
                params={"word": found[0]},
            )
        return opening

    def clean(self) -> dict[str, Any] | None:
        data = super().clean()
        for field in ("plant_name", "legal_name", "opening"):
            text = self.cleaned_data.get(field, "")
            # The opening stands in the mail alone, never on the PDF.
            checks = (refuse_figures_and_verdicts, refuse_undrawable)
            for check in checks[:1] if field == "opening" else checks:
                try:
                    check(text)
                except ValidationError as refusal:
                    self.add_error(field, refusal)
        if (plant := self.cleaned_data.get("plant")) is not None:
            try:
                refuse_undrawable(plant.name)
            except ValidationError as refusal:
                self.add_error("plant", refusal)
        for text in _seller_texts(self._sender):
            try:
                refuse_undrawable(text)
            except ValidationError as refusal:
                self.add_error(None, refusal)
                break
        self._check_days(timezone.localdate())
        return data

    def _check_days(self, today: date) -> None:
        starts, ends, valid = (
            self.cleaned_data.get(field) for field in ("starts_on", "ends_on", "valid_until")
        )
        if starts and ends and not starts < ends <= starts + LONGEST_PERIOD:
            self.add_error("ends_on", _("The end comes after the start, at most three years."))
        elif ends and valid and valid > ends:
            self.add_error("valid_until", _("The offer ends before its period does."))
        if starts and valid and starts <= valid and self._on_trial():
            self.add_error(
                "starts_on",
                _("This plant is on trial: the paid period starts after the offer's last day."),
            )
        if valid and not today <= valid <= today + LONGEST_VALIDITY:
            self.add_error("valid_until", _("Choose a day from today to six months ahead."))

    def _on_trial(self) -> bool:
        plant: Plant | None = self.cleaned_data.get("plant")
        return plant is not None and on_trial(plant.pk)

    def terms(self) -> OfferTerms:
        data = self.cleaned_data
        return OfferTerms(
            plant=data.get("plant"),
            plant_name=data.get("plant_name", ""),
            legal_name=data["legal_name"],
            net_price=data["price"],
            starts_on=data["starts_on"],
            ends_on=data["ends_on"],
            valid_until=data["valid_until"],
            opening=data["opening"],
        )


def _seller_texts(sender: SenderDetails | None) -> list[str]:
    texts: list[str] = []
    if sender is not None:
        texts.extend((sender.name, sender.phone, sender.address, sender.trade_name))
        texts.append(sender.registration)
    texts.append(mailbox.address())
    return texts


class ReminderSendForm(SendForm):
    inbox_checked = forms.BooleanField(
        label=gettext_lazy("I looked in my inbox; there is no answer"),
        error_messages={"required": gettext_lazy("Look in your inbox first.")},
    )


class OfferNoteForm(forms.Form):
    note = forms.CharField(
        required=False,
        max_length=2000,
        widget=forms.Textarea(attrs={"rows": 3}),
        label=gettext_lazy("Note"),
        help_text=gettext_lazy("Only you see it."),
    )


class OfferConfirmationForm(forms.Form):
    revision = forms.IntegerField(widget=forms.HiddenInput)


_ANSWERS: tuple[tuple[str, Any], ...] = (
    (OfferAnswer.NONE, gettext_lazy("Nothing yet")),
    (
        OfferAnswer.TALKING,
        _with_hint(
            gettext_lazy("We are talking"),
            gettext_lazy("An order form or “it is with purchasing” belongs here."),
        ),
    ),
    (OfferAnswer.ACCEPTED, gettext_lazy("They accepted")),
    (
        OfferAnswer.ENDED,
        _with_hint(
            gettext_lazy("They accepted, and it ends early"),
            gettext_lazy("If money goes back, write it in the note."),
        ),
    ),
    (OfferAnswer.DECLINED, gettext_lazy("They do not want it; the offer ends")),
    (
        OfferAnswer.NEW_TERMS,
        gettext_lazy("They asked in writing for other terms; this offer ends"),
    ),
    (OfferAnswer.UNDELIVERED, gettext_lazy("It did not reach the address")),
    (OfferAnswer.NO_MORE_MAIL, gettext_lazy("They want no more of these emails")),
)


class OfferAnswerForm(OfferConfirmationForm, OfferNoteForm):
    answer = forms.ChoiceField(
        required=False,
        choices=_ANSWERS,
        widget=forms.RadioSelect,
        label=gettext_lazy("What happened?"),
    )
    refused_recipients = forms.MultipleChoiceField(
        required=False,
        widget=forms.CheckboxSelectMultiple,
        label=gettext_lazy("Who does not want our emails?"),
    )
    open_until = day_field(
        gettext_lazy("Until when do we keep the offer open?"),
        gettext_lazy("Write a later day if they need time."),
        required=False,
    )
    ended_on = day_field(gettext_lazy("Last day the offer covers"), required=False)
    end_asked_by = LineField(
        required=False, max_length=200, label=gettext_lazy("Who asked for it, and when?")
    )
    accepted_by = LineField(
        required=False,
        max_length=120,
        label=gettext_lazy("Who accepted?"),
        help_text=gettext_lazy(
            "Did the yes come from the person who uses the forecast every day, from a private "
            "address or from another company? Then ask for the person who signs before you record "
            "it."
        ),
    )
    accepted_role = LineField(
        required=False, max_length=120, label=gettext_lazy("Role in the company")
    )
    accepted_on = day_field(gettext_lazy("Date of the answer"), required=False)
    acceptance = LineField(
        required=False,
        max_length=500,
        widget=forms.Textarea(attrs={"rows": 2}),
        label=gettext_lazy("The sentence in the answer"),
        help_text=gettext_lazy("Copy it from the email you received."),
    )

    EVIDENCE = ("accepted_by", "accepted_role", "accepted_on", "acceptance")
    END = ("ended_on", "end_asked_by")

    def __init__(
        self,
        *args: Any,
        promised: date | None,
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
        if self.initial["answer"] not in (OfferAnswer.ACCEPTED, OfferAnswer.ENDED):
            cast(forms.ChoiceField, self.fields["answer"]).choices = [
                choice for choice in _ANSWERS if choice[0] != OfferAnswer.ENDED
            ]
        if promised is not None:
            self.fields["open_until"].help_text = _(
                "If you told the company %(day)s, do not write an earlier day."
            ) % {"day": date_format(promised, "j F Y")}

    def clean(self) -> dict[str, Any] | None:
        data = super().clean()
        answer = self.cleaned_data.get("answer")
        if answer == OfferAnswer.ACCEPTED:
            self._require(self.EVIDENCE, _("Needed for an acceptance."))
        elif answer == OfferAnswer.ENDED:
            self._require(self.END, _("Needed for an early end."))
        elif (
            answer == OfferAnswer.NO_MORE_MAIL
            and self.asks_who_refused
            and not self.cleaned_data.get("refused_recipients")
        ):
            self.add_error("refused_recipients", _("Choose who does not want our emails."))
        return data

    def refused_ids(self) -> list[int]:
        return [int(value) for value in self.cleaned_data.get("refused_recipients") or ()]

    def _require(self, fields: Sequence[str], reason: str) -> None:
        for field in fields:
            if not self.cleaned_data.get(field) and field not in self.errors:
                self.add_error(field, reason)

    def recorded(self) -> OfferAnswer:
        return OfferAnswer(self.cleaned_data["answer"])

    def ended(self) -> EarlyEnd | None:
        if self.recorded() != OfferAnswer.ENDED:
            return None
        return EarlyEnd(self.cleaned_data["ended_on"], self.cleaned_data["end_asked_by"])

    def accepted(self) -> Acceptance | None:
        data = self.cleaned_data
        if self.recorded() != OfferAnswer.ACCEPTED:
            return None
        return Acceptance(
            by=data["accepted_by"],
            role=data["accepted_role"],
            on=data["accepted_on"],
            sentence=data["acceptance"],
        )
