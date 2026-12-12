from decimal import Decimal
from typing import Any

from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from pyracast.api.serializers import FiniteFloat, InputSerializer
from pyracast.epias import MAX_MARKET_ID
from pyracast.errors import ENTER_A_VALUE, UNEXPECTED, DomainError, ErrorCode
from pyracast.plants.capacity import in_force, local_day, row_state
from pyracast.plants.models import (
    GridLevel,
    LicenceKind,
    Plant,
    SchemeKind,
    SellerKind,
    SubscriberGroup,
    TariffTimeStructure,
    ValueSource,
    VoltageLevel,
)
from pyracast.plants.participant import ORGANIZATION_ID_POSITIVE, ParticipantSnapshot
from pyracast.plants.regime import (
    MAX_CONSUMPTION_SITES,
    AddRegime,
    ConsumptionSiteSpec,
    CorrectRegime,
    DeleteRegime,
    InitialRegime,
    RegimeOperation,
    RegimeRow,
    RegimeWarning,
    check_initial_regime,
    plant_balance_groups,
    plant_regime,
    regime_details,
    regime_warnings,
)

LICENCE_KIND_REQUIRED = _("Choose whether the plant is licensed or unlicensed.")
SELLER_REQUIRED = _("Choose who sells the electricity.")


class RegimeConsumptionSiteInput(InputSerializer):
    name = serializers.CharField(max_length=120)
    contract_power_kw = FiniteFloat(
        min_value=0, above=0, required=False, allow_null=True, default=None
    )
    same_metering_point = serializers.BooleanField(required=False, allow_null=True, default=None)
    subscriber_group = serializers.ChoiceField(
        choices=SubscriberGroup.choices, required=False, allow_null=True, default=None
    )
    subscriber_group_other = serializers.CharField(
        max_length=120, required=False, allow_null=True, allow_blank=True, default=None
    )
    voltage_level = serializers.ChoiceField(
        choices=VoltageLevel.choices, required=False, allow_null=True, default=None
    )
    tariff_time_structure = serializers.ChoiceField(
        choices=TariffTimeStructure.choices, required=False, allow_null=True, default=None
    )
    meter_code = serializers.CharField(
        max_length=64, required=False, allow_null=True, allow_blank=True, default=None
    )


class RegimeOperationInput(InputSerializer):
    operation = serializers.ChoiceField(choices=("add", "correct", "delete"))
    revision = serializers.IntegerField(min_value=1, required=False, allow_null=True, default=None)
    entry = serializers.IntegerField(min_value=1, required=False)
    first_day = serializers.DateField(required=False)
    licence_kind = serializers.ChoiceField(choices=LicenceKind.choices, required=False)
    licence_power_mwe = FiniteFloat(
        min_value=0, above=0, required=False, allow_null=True, default=None
    )
    licence_power_mwm = FiniteFloat(
        min_value=0, above=0, required=False, allow_null=True, default=None
    )
    connection_power_mw = FiniteFloat(min_value=0, required=False, allow_null=True, default=None)
    seller = serializers.ChoiceField(choices=SellerKind.choices, required=False)
    aggregator_name = serializers.CharField(
        max_length=200, required=False, allow_null=True, allow_blank=True, default=None
    )
    aggregator_code = serializers.CharField(
        max_length=64, required=False, allow_null=True, allow_blank=True, default=None
    )
    seller_other = serializers.CharField(
        max_length=200, required=False, allow_null=True, allow_blank=True, default=None
    )
    imbalance_cost_share_pct = serializers.DecimalField(
        max_digits=7,
        decimal_places=4,
        min_value=Decimal("0"),
        max_value=Decimal("100"),
        required=False,
        allow_null=True,
        default=None,
    )
    seller_fee_per_mwh = serializers.DecimalField(
        max_digits=14,
        decimal_places=6,
        min_value=Decimal("0"),
        required=False,
        allow_null=True,
        default=None,
    )
    seller_fee_currency = serializers.CharField(
        max_length=3, required=False, allow_null=True, allow_blank=True, default=None
    )
    scheme = serializers.ChoiceField(
        choices=SchemeKind.choices, required=False, allow_null=True, default=None
    )
    scheme_other = serializers.CharField(
        max_length=200, required=False, allow_null=True, allow_blank=True, default=None
    )
    scheme_version = serializers.CharField(
        max_length=64, required=False, allow_null=True, allow_blank=True, default=None
    )
    has_scheme_addition = serializers.BooleanField(required=False, allow_null=True, default=None)
    scheme_addition = serializers.CharField(
        max_length=200, required=False, allow_null=True, allow_blank=True, default=None
    )
    scheme_ends_on = serializers.DateField(required=False, allow_null=True, default=None)
    call_letter_reference = serializers.CharField(
        max_length=120, required=False, allow_null=True, allow_blank=True, default=None
    )
    call_letter_date = serializers.DateField(required=False, allow_null=True, default=None)
    connection_agreement_date = serializers.DateField(required=False, allow_null=True, default=None)
    acceptance_date = serializers.DateField(required=False, allow_null=True, default=None)
    purchase_start = serializers.DateField(required=False, allow_null=True, default=None)
    grid_level = serializers.ChoiceField(
        choices=GridLevel.choices, required=False, allow_null=True, default=None
    )
    feeds_consumer_at_connection_point = serializers.BooleanField(
        required=False, allow_null=True, default=None
    )
    consumption_sites = serializers.ListField(
        child=RegimeConsumptionSiteInput(),
        max_length=MAX_CONSUMPTION_SITES,
        required=False,
        default=list,
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        operation = attrs["operation"]
        if operation == "delete":
            extra = set(self.initial_data.keys()) - {"operation", "revision", "entry"}
            if extra:
                raise serializers.ValidationError({"non_field_errors": [UNEXPECTED]})
            errors: dict[str, list[Any]] = {}
            if attrs.get("revision") is None:
                errors["revision"] = [ENTER_A_VALUE]
            if "entry" not in attrs:
                errors["entry"] = [ENTER_A_VALUE]
            if errors:
                raise serializers.ValidationError(errors)
            return attrs

        required_messages = {
            "first_day": ENTER_A_VALUE,
            "licence_kind": LICENCE_KIND_REQUIRED,
            "seller": SELLER_REQUIRED,
        }
        if operation == "correct":
            required_messages["entry"] = ENTER_A_VALUE
        errors = {}
        if operation == "correct" and attrs.get("revision") is None:
            errors["revision"] = [ENTER_A_VALUE]
        for name, message in sorted(required_messages.items()):
            if name not in attrs:
                errors[name] = [message]
        if errors:
            raise serializers.ValidationError(errors)
        return attrs

    def change(self) -> RegimeOperation:
        data = self.validated_data
        if data["operation"] == "delete":
            return DeleteRegime(data["entry"])
        sites = tuple(
            ConsumptionSiteSpec(
                name=site["name"],
                contract_power_kw=site.get("contract_power_kw"),
                same_metering_point=site.get("same_metering_point"),
                subscriber_group=site.get("subscriber_group"),
                subscriber_group_other=site.get("subscriber_group_other"),
                voltage_level=site.get("voltage_level"),
                tariff_time_structure=site.get("tariff_time_structure"),
                meter_code=site.get("meter_code"),
            )
            for site in data.get("consumption_sites", ())
        )
        row = RegimeRow(
            entry=data.get("entry", 0),
            first_day=data["first_day"],
            licence_kind=data["licence_kind"],
            licence_power_mwe=data.get("licence_power_mwe"),
            licence_power_mwm=data.get("licence_power_mwm"),
            connection_power_mw=data.get("connection_power_mw"),
            seller=data["seller"],
            aggregator_name=data.get("aggregator_name"),
            aggregator_code=data.get("aggregator_code"),
            seller_other=data.get("seller_other"),
            imbalance_cost_share_pct=data.get("imbalance_cost_share_pct"),
            seller_fee_per_mwh=data.get("seller_fee_per_mwh"),
            seller_fee_currency=data.get("seller_fee_currency"),
            scheme=data.get("scheme"),
            scheme_other=data.get("scheme_other"),
            scheme_version=data.get("scheme_version"),
            has_scheme_addition=data.get("has_scheme_addition"),
            scheme_addition=data.get("scheme_addition"),
            scheme_ends_on=data.get("scheme_ends_on"),
            call_letter_reference=data.get("call_letter_reference"),
            call_letter_date=data.get("call_letter_date"),
            connection_agreement_date=data.get("connection_agreement_date"),
            acceptance_date=data.get("acceptance_date"),
            purchase_start=data.get("purchase_start"),
            grid_level=data.get("grid_level"),
            feeds_consumer_at_connection_point=data.get("feeds_consumer_at_connection_point"),
            consumption_sites=sites,
        )
        return AddRegime(row) if data["operation"] == "add" else CorrectRegime(row)


class RegimeConsumptionSiteOutput(serializers.Serializer[dict[str, Any]]):
    position = serializers.IntegerField()
    name = serializers.CharField()
    contract_power_kw = serializers.FloatField(allow_null=True)
    same_metering_point = serializers.BooleanField(allow_null=True)
    subscriber_group = serializers.ChoiceField(choices=SubscriberGroup.choices, allow_null=True)
    subscriber_group_other = serializers.CharField(allow_null=True)
    voltage_level = serializers.ChoiceField(choices=VoltageLevel.choices, allow_null=True)
    tariff_time_structure = serializers.ChoiceField(
        choices=TariffTimeStructure.choices, allow_null=True
    )
    meter_code = serializers.CharField(allow_null=True)
    field_sources = serializers.DictField(
        child=serializers.ChoiceField(choices=ValueSource.choices)
    )


class RegimeRowOutput(serializers.Serializer[dict[str, Any]]):
    entry = serializers.IntegerField()
    first_day = serializers.DateField()
    state = serializers.ChoiceField(choices=("current", "planned", "past"))
    licence_kind = serializers.ChoiceField(choices=LicenceKind.choices)
    licence_power_mwe = serializers.FloatField(allow_null=True)
    licence_power_mwm = serializers.FloatField(allow_null=True)
    connection_power_mw = serializers.FloatField(allow_null=True)
    seller = serializers.ChoiceField(choices=SellerKind.choices)
    aggregator_name = serializers.CharField(allow_null=True)
    aggregator_code = serializers.CharField(allow_null=True)
    seller_other = serializers.CharField(allow_null=True)
    imbalance_cost_share_pct = serializers.CharField(allow_null=True)
    seller_fee_per_mwh = serializers.CharField(allow_null=True)
    seller_fee_currency = serializers.CharField(allow_null=True)
    scheme = serializers.ChoiceField(choices=SchemeKind.choices, allow_null=True)
    scheme_other = serializers.CharField(allow_null=True)
    scheme_version = serializers.CharField(allow_null=True)
    has_scheme_addition = serializers.BooleanField(allow_null=True)
    scheme_addition = serializers.CharField(allow_null=True)
    scheme_ends_on = serializers.DateField(allow_null=True)
    call_letter_reference = serializers.CharField(allow_null=True)
    call_letter_date = serializers.DateField(allow_null=True)
    connection_agreement_date = serializers.DateField(allow_null=True)
    acceptance_date = serializers.DateField(allow_null=True)
    purchase_start = serializers.DateField(allow_null=True)
    grid_level = serializers.ChoiceField(choices=GridLevel.choices, allow_null=True)
    feeds_consumer_at_connection_point = serializers.BooleanField(allow_null=True)
    consumption_sites = RegimeConsumptionSiteOutput(many=True)
    field_sources = serializers.DictField(
        child=serializers.ChoiceField(choices=ValueSource.choices)
    )
    warnings = serializers.ListField(child=serializers.ChoiceField(choices=RegimeWarning.choices))


class RegimeOutput(serializers.Serializer[dict[str, Any]]):
    revision = serializers.IntegerField()
    rows = RegimeRowOutput(many=True)


COMMERCIAL_TERM_FIELDS = frozenset(
    {"imbalance_cost_share_pct", "seller_fee_per_mwh", "seller_fee_currency"}
)


def serialize_plant_regime(
    plant: Plant, *, include_commercial_terms: bool = True
) -> dict[str, Any] | None:
    loaded = plant_regime(plant)
    if loaded is None:
        return None
    revision, rows = loaded
    today = local_day(timezone.now(), plant.region.timezone)
    current = in_force(rows, today)
    balance_groups = (
        plant_balance_groups(plant)
        if include_commercial_terms and any(row.seller == SellerKind.AGGREGATOR for row in rows)
        else ()
    )
    serialized: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        next_day = rows[index + 1].first_day if index + 1 < len(rows) else None
        raw = regime_details(row)
        if not include_commercial_terms:
            raw = {
                **raw,
                "imbalance_cost_share_pct": None,
                "seller_fee_per_mwh": None,
                "seller_fee_currency": None,
                "field_sources": {
                    key: value
                    for key, value in row.field_sources.items()
                    if key not in COMMERCIAL_TERM_FIELDS
                },
            }
        serialized.append(
            {
                "entry": row.entry,
                "state": row_state(row, current, today),
                **raw,
                "warnings": (
                    [warning.value for warning in regime_warnings(row, next_day, balance_groups)]
                    if include_commercial_terms
                    else []
                ),
            }
        )
    serialized.reverse()
    return {"revision": revision, "rows": serialized}


class BalanceGroupOutput(serializers.Serializer[dict[str, Any]]):
    id = serializers.IntegerField()
    starts_on = serializers.DateField()
    ends_before = serializers.DateField(allow_null=True)
    group_name = serializers.CharField(allow_null=True)
    group_code = serializers.CharField(allow_null=True)
    damping_pct = serializers.CharField(allow_null=True)
    field_sources = serializers.DictField(
        child=serializers.ChoiceField(choices=ValueSource.choices)
    )
    warnings = serializers.ListField(child=serializers.ChoiceField(choices=RegimeWarning.choices))


class MarketParticipantOutput(serializers.Serializer[dict[str, Any]]):
    revision = serializers.IntegerField()
    organization_id = serializers.CharField(allow_null=True)
    name = serializers.CharField(allow_null=True)
    field_sources = serializers.DictField(
        child=serializers.ChoiceField(choices=ValueSource.choices)
    )
    balance_groups = BalanceGroupOutput(many=True)


class MarketParticipantConflict(serializers.Serializer[dict[str, Any]]):
    code = serializers.ChoiceField(choices=ErrorCode.choices)
    message = serializers.CharField()
    current = MarketParticipantOutput()


def serialize_participant(snapshot: ParticipantSnapshot) -> dict[str, Any]:
    return {
        "revision": snapshot.revision,
        "organization_id": (
            str(snapshot.organization_id) if snapshot.organization_id is not None else None
        ),
        "name": snapshot.name,
        "field_sources": dict(snapshot.field_sources),
        "balance_groups": [
            {
                "id": group.id,
                "starts_on": group.starts_on.isoformat(),
                "ends_before": group.ends_before.isoformat() if group.ends_before else None,
                "group_name": group.group_name,
                "group_code": group.group_code,
                "damping_pct": (
                    f"{group.damping_pct:.4f}" if group.damping_pct is not None else None
                ),
                "field_sources": dict(group.field_sources),
                "warnings": [warning.value for warning in group.warnings],
            }
            for group in snapshot.balance_groups
        ],
    }


class StrictTextField(serializers.CharField):
    def to_internal_value(self, data: Any) -> str:
        if not isinstance(data, str):
            raise serializers.ValidationError(ORGANIZATION_ID_POSITIVE)
        return super().to_internal_value(data)


class MarketParticipantInput(InputSerializer):
    expected_revision = serializers.IntegerField(min_value=0)
    organization_id = StrictTextField(
        required=False, allow_null=True, allow_blank=True, default=None
    )
    name = serializers.CharField(
        max_length=200, required=False, allow_null=True, allow_blank=True, default=None
    )

    def validate_organization_id(self, value: str | None) -> int | None:
        if not value:
            return None
        if (
            not value.isascii()
            or not value.isdigit()
            or value.startswith("0")
            or len(value) > 19
            or int(value) > MAX_MARKET_ID
        ):
            raise serializers.ValidationError(ORGANIZATION_ID_POSITIVE)
        return int(value)


class BalanceGroupOperationInput(InputSerializer):
    operation = serializers.ChoiceField(choices=("add", "correct", "revoke"))
    expected_revision = serializers.IntegerField(min_value=0)
    membership_id = serializers.IntegerField(min_value=1, required=False)
    starts_on = serializers.DateField(required=False)
    ends_before = serializers.DateField(required=False, allow_null=True, default=None)
    group_name = serializers.CharField(
        max_length=200, required=False, allow_null=True, allow_blank=True, default=None
    )
    group_code = serializers.CharField(
        max_length=64, required=False, allow_null=True, allow_blank=True, default=None
    )
    damping_pct = serializers.DecimalField(
        max_digits=7,
        decimal_places=4,
        min_value=Decimal("0"),
        max_value=Decimal("100"),
        required=False,
        allow_null=True,
        default=None,
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        operation = attrs["operation"]
        if operation == "revoke":
            extra = set(self.initial_data.keys()) - {
                "operation",
                "expected_revision",
                "membership_id",
            }
            if extra:
                raise serializers.ValidationError({"non_field_errors": [UNEXPECTED]})
            if "membership_id" not in attrs:
                raise serializers.ValidationError({"membership_id": [ENTER_A_VALUE]})
            return attrs
        errors: dict[str, list[Any]] = {}
        if "starts_on" not in attrs:
            errors["starts_on"] = [ENTER_A_VALUE]
        if operation == "correct" and "membership_id" not in attrs:
            errors["membership_id"] = [ENTER_A_VALUE]
        if errors:
            raise serializers.ValidationError(errors)
        return attrs


def validate_initial_regime_attrs(attrs: dict[str, Any]) -> InitialRegime:
    initial = InitialRegime(
        licence_kind=attrs["licence_kind"],
        seller=attrs["seller"],
        feeds_consumer_at_connection_point=attrs.get("feeds_consumer_at_connection_point"),
    )
    try:
        check_initial_regime(initial)
    except DomainError as error:
        field_name = error.field or "non_field_errors"
        raise serializers.ValidationError({field_name: error.messages}) from error
    return initial
