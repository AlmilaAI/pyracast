from collections.abc import Collection
from enum import StrEnum
from typing import Any

from django import forms
from django.db.models import QuerySet
from django.utils.translation import gettext_lazy

from pyracast.outreach.wording import refuse_figures_and_verdicts
from pyracast.plants.models import Plant
from pyracast.plants.report_identity import truncate_label
from pyracast.platform_admin.outreach_forms import LineField, TextForm

# The subject has 120 characters; the rest of each line below is far shorter than the difference.
_NAME_LENGTH = 70


def introduction(greeting: str, plant_name: str, *, reads_plan: bool) -> dict[str, str]:
    """For a plant whose figures say nothing yet; it names none."""
    name = truncate_label(plant_name, _NAME_LENGTH)
    beside = "KGÜP’ünüzle" if reads_plan else "gerçekleşen üretimle"  # noqa: RUF001 -- Turkish copy.
    return {
        "subject": f"{name}: ertesi günün üretim tahmini",
        "message": f"{greeting}\n\nPyracast, güneş santrallerinin ertesi günkü üretimini saat "
        "saat tahmin eder ve her sabah e-postayla gönderir.\n\n"
        f"{name} için tahminimizi 30 gün ücretsiz deneyip {beside} kendiniz karşılaştırmak "  # noqa: RUF001 -- Turkish copy.
        "ister misiniz? Deneme kendiliğinden ücretli hizmete dönüşmez; size borç doğurmaz.",
    }


def comparison_text(
    greeting: str, plant_name: str, period: str, *, to_a_user: bool
) -> tuple[str, str]:
    name = truncate_label(plant_name, _NAME_LENGTH)
    we = (
        ""
        if to_a_user
        else "Güneş santrallerine ertesi günün saatlik üretim tahminini gönderiyoruz; "
    )
    return (
        f"{name}: {period} tahmin karşılaştırması",  # noqa: RUF001 -- Turkish copy.
        f"{greeting}\n\n{we}{name} için KGÜP’ü ve bizim tahminimizi, gerçekleşen üretimle saat "  # noqa: RUF001 -- Turkish copy.
        "saat karşılaştırdım.",  # noqa: RUF001 -- Turkish copy.
    )


def table_text(greeting: str, plant_name: str) -> tuple[str, str]:
    name = truncate_label(plant_name, _NAME_LENGTH)
    return (
        f"{name}: saatlik karşılaştırma tablosu",  # noqa: RUF001 -- Turkish copy.
        f"{greeting}\n\n{name} için istediğiniz saatlik tablo ekte. Her saatin üretimi, "
        "ilk KGÜP’ü ve bizim tahminimiz içindedir.",  # noqa: RUF001 -- Turkish copy.
    )


class Closing(StrEnum):
    TABLE = "table"
    TRIAL = "trial"
    CALL = "call"
    OUTAGE = "outage"


_CLOSING_LABELS = {
    Closing.TABLE: gettext_lazy("The hourly table (Excel)"),
    Closing.TRIAL: gettext_lazy("A free trial of 30 days"),
    Closing.CALL: gettext_lazy("A phone call"),
    Closing.OUTAGE: gettext_lazy("Ask about outages we do not know"),
}
CLOSING_SENTENCES = {
    Closing.TABLE: "Kendiniz kontrol edebilmeniz için saatlik tabloyu Excel olarak göndereyim mi?",
    Closing.TRIAL: "Tahminimizi 30 gün ücretsiz denemek ister misiniz?",
    Closing.CALL: "Sonuçları telefonda kısaca konuşmak ister misiniz?",  # noqa: RUF001 -- Turkish copy.
    Closing.OUTAGE: "Bu dönemde sistemde kayıtlı olmayan bir arıza veya bakım oldu mu?",  # noqa: RUF001 -- Turkish copy.
}


class ComparisonsForm(forms.Form):
    submission = forms.UUIDField(widget=forms.HiddenInput)
    seen = forms.CharField(widget=forms.HiddenInput)
    closing = forms.ChoiceField(label=gettext_lazy("What does the last sentence offer?"))

    def __init__(self, *args: Any, to_users: Collection[bool], **kwargs: Any) -> None:
        """`to_users`: whether each company uses us already; the sentence must suit them all."""
        super().__init__(*args, **kwargs)
        kept_back = {Closing.TRIAL if to_a_user else Closing.OUTAGE for to_a_user in to_users}
        self.fields["closing"].choices = [  # type: ignore[attr-defined]
            (closing.value, label)
            for closing, label in _CLOSING_LABELS.items()
            if closing not in kept_back
        ]


class ComparisonForm(ComparisonsForm):
    period = forms.TypedChoiceField(
        coerce=int,
        label=gettext_lazy("Period"),
        error_messages={"required": gettext_lazy("Choose a period.")},
    )

    def __init__(self, *args: Any, sendable: Collection[int], **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fields["period"].choices = [(index, index) for index in sendable]  # type: ignore[attr-defined]


class OwnTextForm(TextForm):
    def __init__(self, *args: Any, plants: QuerySet[Plant], **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if plants:
            self.fields["plant"] = forms.ModelChoiceField(
                queryset=plants,
                required=False,
                empty_label=gettext_lazy("No comparison"),
                label=gettext_lazy("Add last month's comparison with the KGÜP"),
            )

    def add_error(self, field: str | None, error: Any) -> None:
        """A refused comparison is no longer chosen: the next press sends the text alone."""
        super().add_error(field, error)
        if field == "plant":
            # Unpacking a QueryDict gives lists; its items are the values.
            self.data = dict(self.data.items()) | {"plant": ""}


class ClosingTextForm(TextForm):
    """The figures stand between the text and this sentence."""

    closing = LineField(
        max_length=300,
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
        label=gettext_lazy("Last sentence"),
    )

    def clean_closing(self) -> str:
        closing: str = self.cleaned_data["closing"]
        refuse_figures_and_verdicts(closing)
        return closing
