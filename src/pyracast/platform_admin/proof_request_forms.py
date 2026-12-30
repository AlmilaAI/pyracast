from django import forms
from django.utils.translation import gettext_lazy as _

from pyracast.outreach.models import AuthorityVerificationMethod
from pyracast.outreach.proof_preview import Selection
from pyracast.outreach.proof_release import LINK_DAYS, Authority


class PeriodForm(forms.Form):
    plant_id = forms.IntegerField(required=False, min_value=1, max_value=2**63 - 1)
    first_day = forms.DateField(input_formats=["%Y-%m-%d"])
    last_day = forms.DateField(input_formats=["%Y-%m-%d"])

    def selection(self) -> Selection:
        fields = self.cleaned_data
        return Selection(fields["plant_id"], fields["first_day"], fields["last_day"])


class VerificationForm(forms.Form):
    verification_method = forms.ChoiceField(
        choices=[("", "—"), *AuthorityVerificationMethod.choices],
        widget=forms.Select(attrs={"form": "proof"}),
        label=_("Authority check"),
    )
    verification_note = forms.CharField(
        max_length=300,
        widget=forms.Textarea(attrs={"rows": 2, "form": "proof"}),
        label=_("How did you confirm authority?"),
    )
    confirmed_eic = forms.CharField(required=False, max_length=16)
    ttl_days = forms.TypedChoiceField(
        choices=[(days, str(days)) for days in LINK_DAYS],
        widget=forms.Select(attrs={"form": "proof"}),
        coerce=int,
        initial=14,
        label=_("Link validity in days"),
        required=False,
    )

    def authority(self) -> Authority:
        data = self.cleaned_data
        return Authority(
            data["verification_method"], data["verification_note"], data["confirmed_eic"]
        )
