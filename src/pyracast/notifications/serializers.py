import re
from datetime import time
from typing import Any

from django.utils.translation import gettext
from rest_framework import serializers
from rest_framework.fields import empty

from pyracast.accounts.models import Language
from pyracast.api.serializers import InputSerializer
from pyracast.notifications.first_email import FirstEmailWait
from pyracast.notifications.first_schedule import FirstReader
from pyracast.notifications.models import (
    MAX_RECIPIENT_LIMIT,
    SEND_TIMES,
    ForecastUpdates,
    NotificationDeliveryError,
    NotificationDeliveryStatus,
    PreparedMessageKind,
    RecipientRole,
    ReminderState,
    ReturnKind,
)
from pyracast.notifications.operations import (
    RECIPIENT_MAX_LENGTH,
    AddressChoice,
    MemberChoice,
    validate_recipient,
)
from pyracast.notifications.overview import (
    AddedAddress,
    AddressRole,
    MemberAddress,
    MemberKind,
    ReminderAddresses,
    ReminderDelivery,
    ReminderOutcome,
    ReminderOverview,
    ReminderSummary,
)
from pyracast.notifications.recipients import recipient_key
from pyracast.notifications.unreachable_decisions import ReturnedAddress
from pyracast.plants.serializers import ForecastReasonOutput

DISCLOSURE = r"^[0-9a-f]{64}$"
SEND_CLOCKS = [f"{clock:%H:%M}" for clock in SEND_TIMES]


class DisclosureField(serializers.RegexField):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(DISCLOSURE, trim_whitespace=False, **kwargs)

    def to_internal_value(self, data: Any) -> str:
        if not isinstance(data, str) or re.fullmatch(DISCLOSURE, data) is None:
            self.fail("invalid")
        return data


class MemberSetField(DisclosureField):
    """Required on the wire; an absent token reaches `configure_reminders` as `None`, which
    answers the schedule conflict instead of a field error, so the form reloads."""

    def validate_empty_values(self, data: Any) -> tuple[bool, Any]:
        if data is empty:
            return True, None
        return super().validate_empty_values(data)


def _validated_address(value: str) -> str:
    validate_recipient(value)
    return value


class AddressRoleInput(InputSerializer):
    address = serializers.EmailField(max_length=RECIPIENT_MAX_LENGTH)
    role = serializers.ChoiceField(choices=RecipientRole.choices, allow_null=True)
    memberships = serializers.ListField(
        child=serializers.IntegerField(min_value=1), max_length=MAX_RECIPIENT_LIMIT
    )

    validate_address = staticmethod(_validated_address)


class MemberRoleInput(InputSerializer):
    memberships = serializers.ListField(
        child=serializers.IntegerField(min_value=1), max_length=MAX_RECIPIENT_LIMIT
    )
    address = serializers.EmailField(max_length=RECIPIENT_MAX_LENGTH)
    role = serializers.ChoiceField(choices=RecipientRole.choices, allow_null=True)

    validate_address = staticmethod(_validated_address)


class ReminderInput(InputSerializer):
    enabled = serializers.BooleanField()
    include_workspace_members = serializers.BooleanField()
    language = serializers.ChoiceField(choices=Language.choices)
    recipients = serializers.ListField(
        child=serializers.EmailField(max_length=RECIPIENT_MAX_LENGTH),
        max_length=MAX_RECIPIENT_LIMIT,
    )
    expected_revision = serializers.IntegerField(min_value=0)
    expected_member_set = MemberSetField()
    hide_recipients = serializers.BooleanField(required=False)
    send_time = serializers.ChoiceField(choices=SEND_CLOCKS, required=False)
    updates = serializers.ChoiceField(choices=ForecastUpdates.choices, required=False)
    # A list field publishes its bound as maxItems; a list serializer's bound is not published.
    address_roles = serializers.ListField(
        child=AddressRoleInput(), required=False, max_length=MAX_RECIPIENT_LIMIT
    )
    member_roles = serializers.ListField(
        child=MemberRoleInput(), required=False, max_length=MAX_RECIPIENT_LIMIT
    )
    disclosure = DisclosureField(required=False)

    @staticmethod
    def validate_send_time(value: str) -> time:
        return time.fromisoformat(value)

    @staticmethod
    def validate_recipients(value: list[str]) -> list[str]:
        for address in value:
            validate_recipient(address)
        return value

    @staticmethod
    def validate_member_roles(value: list[dict[str, Any]]) -> list[MemberChoice]:
        keys = {recipient_key(entry["address"]) for entry in value}
        memberships = [pk for entry in value for pk in set(entry["memberships"])]
        if len(set(memberships)) != len(memberships) or len(keys) != len(value):
            raise serializers.ValidationError(gettext("Choose each member's role once."))
        return [
            MemberChoice(
                frozenset(entry["memberships"]),
                entry["address"],
                None if entry["role"] is None else RecipientRole(entry["role"]),
            )
            for entry in value
        ]

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if (entries := attrs.get("address_roles")) is None:
            return attrs
        keys = [recipient_key(entry["address"]) for entry in entries]
        if len(set(keys)) != len(keys) or not set(keys) <= {
            recipient_key(address) for address in attrs["recipients"]
        }:
            raise serializers.ValidationError(
                {"address_roles": gettext("Choose a role once for each address of the recipients.")}
            )
        attrs["address_roles"] = [
            AddressChoice(
                entry["address"],
                None if entry["role"] is None else RecipientRole(entry["role"]),
                frozenset(entry["memberships"]),
            )
            for entry in entries
        ]
        return attrs


class AddressRoleOutput(serializers.Serializer[AddressRole]):
    address = serializers.EmailField()
    role = serializers.ChoiceField(choices=RecipientRole.choices)


class ReturnedAddressOutput(serializers.Serializer[ReturnedAddress]):
    address = serializers.EmailField()
    kind = serializers.ChoiceField(choices=ReturnKind.choices)


class ReminderDeliveryOutput(serializers.Serializer[ReminderDelivery]):
    id = serializers.IntegerField()
    scheduled_for = serializers.DateTimeField()
    is_update = serializers.BooleanField()
    status = serializers.ChoiceField(choices=NotificationDeliveryStatus.choices)
    last_error = serializers.ChoiceField(
        choices=NotificationDeliveryError.choices, allow_blank=True
    )
    forecast_status = serializers.ChoiceField(choices=PreparedMessageKind.choices, allow_null=True)
    forecast_complete = serializers.BooleanField(allow_null=True)
    collected_at = serializers.DateTimeField(allow_null=True)
    late = serializers.BooleanField(allow_null=True)
    source_age_seconds = serializers.FloatField(allow_null=True)
    sent_at = serializers.DateTimeField(allow_null=True)
    recipient_count = serializers.IntegerField(allow_null=True)
    recipients = serializers.ListField(child=serializers.EmailField(), allow_null=True)
    recipient_roles = AddressRoleOutput(many=True, allow_null=True)
    returned = ReturnedAddressOutput(many=True, allow_null=True)


class MemberAddressOutput(serializers.Serializer[MemberAddress]):
    memberships = serializers.ListField(child=serializers.IntegerField())
    address = serializers.EmailField()
    kind = serializers.ChoiceField(choices=[kind.value for kind in MemberKind])
    role = serializers.ChoiceField(choices=RecipientRole.choices, allow_null=True)
    placement = serializers.ChoiceField(choices=RecipientRole.choices)


class AddedAddressOutput(serializers.Serializer[AddedAddress]):
    address = serializers.EmailField()
    role = serializers.ChoiceField(choices=RecipientRole.choices, allow_null=True)
    placement = serializers.ChoiceField(choices=RecipientRole.choices)
    eligible = serializers.BooleanField()
    memberships = serializers.ListField(child=serializers.IntegerField())


class ReminderAddressesOutput(serializers.Serializer[ReminderAddresses]):
    recipients = serializers.ListField(child=serializers.EmailField())
    workspace_recipients = serializers.ListField(child=serializers.EmailField())
    members = MemberAddressOutput(many=True)
    added = AddedAddressOutput(many=True)
    stopped = serializers.ListField(child=serializers.EmailField(), required=False)


class FirstEmailWaitOutput(serializers.Serializer[FirstEmailWait]):
    reasons = ForecastReasonOutput(many=True)
    starts_on = serializers.DateField(allow_null=True)


class ReminderOutput(serializers.Serializer[ReminderOverview]):
    enabled = serializers.BooleanField()
    state = serializers.ChoiceField(choices=ReminderState.choices)
    revision = serializers.IntegerField()
    include_workspace_members = serializers.BooleanField()
    hide_recipients = serializers.BooleanField()
    language = serializers.ChoiceField(choices=Language.choices)
    send_time = serializers.ChoiceField(choices=SEND_CLOCKS)
    updates = serializers.ChoiceField(choices=ForecastUpdates.choices)
    next_send_at = serializers.DateTimeField(allow_null=True)
    files_plan = serializers.BooleanField()
    recipient_limit = serializers.IntegerField()
    recipient_count = serializers.IntegerField()
    workspace_member_count = serializers.IntegerField()
    recipient_limit_exceeded = serializers.BooleanField()
    addresses = ReminderAddressesOutput(allow_null=True)
    member_set = serializers.RegexField(DISCLOSURE, allow_null=True)
    deliveries = ReminderDeliveryOutput(many=True)
    forecasts_off_since = serializers.DateField(allow_null=True)
    first_email = FirstEmailWaitOutput(allow_null=True)
    awaits_first_approval = serializers.BooleanField()
    first_email_to = serializers.ChoiceField(choices=list(FirstReader), allow_null=True)


class ReminderPreviewOutput(ReminderOutput):
    disclosure = serializers.RegexField(DISCLOSURE)


class ReminderOutcomeOutput(serializers.Serializer[ReminderOutcome]):
    scheduled_for = serializers.DateTimeField()
    status = serializers.ChoiceField(choices=NotificationDeliveryStatus.choices)
    last_error = serializers.ChoiceField(
        choices=NotificationDeliveryError.choices, allow_blank=True
    )


class ReminderSummaryOutput(serializers.Serializer[ReminderSummary]):
    state = serializers.ChoiceField(choices=ReminderState.choices)
    last_delivery = ReminderOutcomeOutput(allow_null=True)
