from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal
from itertools import pairwise
from math import isfinite
from typing import Literal, TypedDict

from django.contrib.auth.models import User
from django.contrib.postgres.expressions import ArraySubquery
from django.db import models, transaction
from django.db.models import F, Max, OuterRef, QuerySet, Subquery, TextField
from django.db.models.functions import Cast, JSONObject
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from pyracast.accounts.authorization import (
    Platform,
    WorkspaceAccess,
    authorize_change,
    require_platform_admin,
)
from pyracast.accounts.models import WorkspaceRole
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.plants.capacity import (
    DELETE_CURRENT,
    DUPLICATE_DAY,
    EARLIER_DAY,
    EQUAL_AFTER,
    EQUAL_BEFORE,
    in_force,
    local_day,
    with_latest_capacity,
)
from pyracast.plants.events import record_plant_event
from pyracast.plants.models import (
    BalanceGroupMembership,
    GridLevel,
    LicenceKind,
    Plant,
    PlantConsumptionSite,
    PlantEventAction,
    PlantRegime,
    PlantRegimeEvidence,
    PlantRegimeRow,
    RegimeEvidenceKind,
    RegimeOrigin,
    SchemeKind,
    SellerKind,
    SubscriberGroup,
    TariffTimeStructure,
    ValueSource,
    VoltageLevel,
)
from pyracast.plants.parameters import declaration, without_negative_zero
from pyracast.regions.models import Region, RegionStatus

PCT_QUANTUM = Decimal("0.0001")
FEE_QUANTUM = Decimal("0.000001")
MAX_CONSUMPTION_SITES = 50
MAX_PURCHASE_START_YEAR = date.max.year - 10

LICENSED_SELLERS = frozenset({SellerKind.SELF, SellerKind.AGGREGATOR, SellerKind.OTHER})
UNLICENSED_SELLERS = frozenset(
    {SellerKind.INCUMBENT_SUPPLIER, SellerKind.AGGREGATOR, SellerKind.NONE, SellerKind.OTHER}
)
LICENSED_SCHEMES = frozenset(
    {SchemeKind.MARKET, SchemeKind.YEKDEM, SchemeKind.YEKA, SchemeKind.OTHER}
)
UNLICENSED_SCHEMES = frozenset({SchemeKind.UNLICENSED_PURCHASE, SchemeKind.OTHER})
SCHEME_DETAIL_SCHEMES = frozenset({SchemeKind.YEKDEM, SchemeKind.YEKA, SchemeKind.OTHER})
COMMERCIAL_SELLERS = frozenset({SellerKind.AGGREGATOR, SellerKind.OTHER})
MAX_SELLER_FEE_PER_MWH = Decimal("100000000")

LICENSED_SELLER_ERROR = _(
    "Choose the plant's own company, an aggregator or other for a licensed plant."
)
UNLICENSED_SELLER_ERROR = _(
    "Choose an incumbent supplier, an aggregator, nobody or other for an unlicensed plant."
)
LICENSED_SCHEME_ERROR = _("Choose Market, YEKDEM, YEKA or Other for a licensed plant.")
UNLICENSED_SCHEME_ERROR = _("Choose Unlicensed surplus purchase or Other for an unlicensed plant.")
UNLICENSED_GRID_LEVEL_REFUSED = _("Grid level for an unlicensed plant is maintained by Pyracast.")
LICENSED_ONLY_FIELD = _("This field applies only to a licensed plant.")
UNLICENSED_ONLY_FIELD = _("This field applies only to an unlicensed plant.")
CONSUMPTION_SITES_REQUIRE_FEEDING = _(
    "Indicate that the plant feeds a consumer at the same connection point before adding sites."
)
AGGREGATOR_ONLY_FIELD = _("This field applies only when an aggregator sells the electricity.")
OTHER_SELLER_ONLY_FIELD = _("This field applies only when seller is Other.")
SELLER_OTHER_REQUIRED = _("Describe who sells the electricity.")
COMMERCIAL_TERMS_ONLY_FIELD = _(
    "Commercial terms apply only when an aggregator or another third party sells the electricity."
)
OTHER_SCHEME_ONLY_FIELD = _("This field applies only when scheme is Other.")
SCHEME_DETAIL_ONLY_FIELD = _("This field applies only to YEKDEM, YEKA or Other schemes.")
SCHEME_ADDITION_SCHEME_REQUIRED = _("Choose a support scheme before setting a scheme addition.")
SCHEME_ADDITION_REQUIRES_FLAG = _("Mark that the plant has a scheme addition before describing it.")
FEE_CURRENCY_REQUIRED = _("Choose a three-letter currency code when a fee per MWh is entered.")
FEE_CURRENCY_WITHOUT_FEE = _("Enter a fee per MWh before setting a fee currency.")
POSITIVE_NUMBER = _("Enter a value above 0.")
NONNEGATIVE_NUMBER = _("Enter 0 or a higher value.")
PERCENT_RANGE = _("Enter a percentage from 0 to 100.")
SITE_NAME_REQUIRED = _("Enter a name for the consumption site.")
OTHER_GROUP_ONLY_FIELD = _("This field applies only when subscriber group is Other.")
EVIDENCE_REFERENCE_REQUIRED = _("Enter the document or registry reference you checked.")
UNLICENSED_ROW_REQUIRED = _("Only an unlicensed regime row can have its grid level corrected.")
PURCHASE_START_TOO_LATE = _("Choose a purchase period start date in 9989 or earlier.")


class RegimeWarning(models.TextChoices):
    AGGREGATOR_BEFORE_TEN_YEARS = (
        "aggregator_before_ten_years",
        _(
            "An unlicensed plant can join an aggregator's portfolio only after "
            "its ten-year purchase period ends."
        ),
    )
    AGGREGATOR_OVER_100_MW = (
        "aggregator_over_100_mw",
        _(
            "If more than 100 MW of electrical installed power is in operation, "
            "a licensed plant cannot join an aggregator's portfolio."
        ),
    )
    AGGREGATOR_WITH_BALANCE_GROUP = (
        "aggregator_with_balance_group",
        _(
            "This plant's imbalance is carried by the aggregator, "
            "not by your company's balance group."
        ),
    )


def _clean_text(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


@dataclass(frozen=True)
class InitialRegime:
    licence_kind: str
    seller: str
    seller_other: str | None = None
    feeds_consumer_at_connection_point: bool | None = None
    seller_source: str = ValueSource.DECLARED


@dataclass(frozen=True)
class ConsumptionSiteSpec:
    name: str
    contract_power_kw: float | None = None
    same_metering_point: bool | None = None
    subscriber_group: str | None = None
    subscriber_group_other: str | None = None
    voltage_level: str | None = None
    tariff_time_structure: str | None = None
    meter_code: str | None = None
    field_sources: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", self.name.strip())
        object.__setattr__(self, "contract_power_kw", without_negative_zero(self.contract_power_kw))
        object.__setattr__(self, "subscriber_group_other", _clean_text(self.subscriber_group_other))
        object.__setattr__(self, "meter_code", _clean_text(self.meter_code))
        object.__setattr__(self, "field_sources", dict(sorted(self.field_sources.items())))


@dataclass(frozen=True)
class RegimeRow:
    entry: int
    first_day: date
    licence_kind: str
    seller: str
    licence_power_mwe: float | None = None
    licence_power_mwm: float | None = None
    connection_power_mw: float | None = None
    aggregator_name: str | None = None
    aggregator_code: str | None = None
    seller_other: str | None = None
    imbalance_cost_share_pct: Decimal | None = None
    seller_fee_per_mwh: Decimal | None = None
    seller_fee_currency: str | None = None
    scheme: str | None = None
    scheme_other: str | None = None
    scheme_version: str | None = None
    has_scheme_addition: bool | None = None
    scheme_addition: str | None = None
    scheme_ends_on: date | None = None
    call_letter_reference: str | None = None
    call_letter_date: date | None = None
    connection_agreement_date: date | None = None
    acceptance_date: date | None = None
    purchase_start: date | None = None
    grid_level: str | None = None
    feeds_consumer_at_connection_point: bool | None = None
    consumption_sites: tuple[ConsumptionSiteSpec, ...] = ()
    field_sources: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for attr in ("licence_power_mwe", "licence_power_mwm", "connection_power_mw"):
            object.__setattr__(self, attr, without_negative_zero(getattr(self, attr)))
        for attr in (
            "aggregator_name",
            "aggregator_code",
            "seller_other",
            "scheme_other",
            "scheme_version",
            "scheme_addition",
            "call_letter_reference",
        ):
            object.__setattr__(self, attr, _clean_text(getattr(self, attr)))
        currency = _clean_text(self.seller_fee_currency)
        object.__setattr__(
            self, "seller_fee_currency", currency.upper() if currency is not None else None
        )
        if self.imbalance_cost_share_pct is not None:
            object.__setattr__(
                self,
                "imbalance_cost_share_pct",
                Decimal(self.imbalance_cost_share_pct).quantize(PCT_QUANTUM),
            )
        if self.seller_fee_per_mwh is not None:
            object.__setattr__(
                self,
                "seller_fee_per_mwh",
                Decimal(self.seller_fee_per_mwh).quantize(FEE_QUANTUM),
            )
        object.__setattr__(self, "field_sources", dict(sorted(self.field_sources.items())))

    @property
    def values(self) -> tuple[object, ...]:
        return (
            self.licence_kind,
            self.licence_power_mwe,
            self.licence_power_mwm,
            self.connection_power_mw,
            self.seller,
            self.aggregator_name,
            self.aggregator_code,
            self.seller_other,
            self.imbalance_cost_share_pct,
            self.seller_fee_per_mwh,
            self.seller_fee_currency,
            self.scheme,
            self.scheme_other,
            self.scheme_version,
            self.has_scheme_addition,
            self.scheme_addition,
            self.scheme_ends_on,
            self.call_letter_reference,
            self.call_letter_date,
            self.connection_agreement_date,
            self.acceptance_date,
            self.purchase_start,
            self.grid_level,
            self.feeds_consumer_at_connection_point,
            self.consumption_sites,
            self.field_sources,
        )


@dataclass(frozen=True)
class AddRegime:
    row: RegimeRow
    provided: frozenset[str] | None = None


@dataclass(frozen=True)
class CorrectRegime:
    row: RegimeRow
    provided: frozenset[str] | None = None


@dataclass(frozen=True)
class DeleteRegime:
    entry: int


type RegimeOperation = AddRegime | CorrectRegime | DeleteRegime


class ConsumptionSiteJSON(TypedDict):
    position: int
    name: str
    contract_power_kw: float | None
    same_metering_point: bool | None
    subscriber_group: str | None
    subscriber_group_other: str | None
    voltage_level: str | None
    tariff_time_structure: str | None
    meter_code: str | None
    field_sources: dict[str, str]


class RegimeRowJSON(TypedDict):
    entry: int
    first_day: str
    licence_kind: str
    licence_power_mwe: float | None
    licence_power_mwm: float | None
    connection_power_mw: float | None
    seller: str
    aggregator_name: str | None
    aggregator_code: str | None
    seller_other: str | None
    imbalance_cost_share_pct: str | None
    seller_fee_per_mwh: str | None
    seller_fee_currency: str | None
    scheme: str | None
    scheme_other: str | None
    scheme_version: str | None
    has_scheme_addition: bool | None
    scheme_addition: str | None
    scheme_ends_on: str | None
    call_letter_reference: str | None
    call_letter_date: str | None
    connection_agreement_date: str | None
    acceptance_date: str | None
    purchase_start: str | None
    grid_level: str | None
    feeds_consumer_at_connection_point: bool | None
    field_sources: dict[str, str]
    consumption_sites: list[ConsumptionSiteJSON]


class BalanceGroupRangeJSON(TypedDict):
    starts_on: str
    ends_before: str | None


class RegimeConflictError(ConflictError):
    def __init__(self, plant: Plant) -> None:
        super().__init__(ErrorCode.REGIME_ENTRY_CHANGED)
        self.current = plant


def ten_years_after(purchase_start: date) -> date:
    target_year = purchase_start.year + 10
    if purchase_start.month == 2 and purchase_start.day == 29:
        return date(target_year, 2, 28)
    return date(target_year, purchase_start.month, purchase_start.day)


def unlicensed_purchase_phase(
    row: RegimeRow, today: date
) -> tuple[Literal["before", "within", "after"], date] | None:
    if (
        row.licence_kind != LicenceKind.UNLICENSED
        or row.scheme != SchemeKind.UNLICENSED_PURCHASE
        or row.purchase_start is None
    ):
        return None
    if today < row.purchase_start:
        return ("before", row.purchase_start)
    ends_on = ten_years_after(row.purchase_start)
    return ("within" if today < ends_on else "after", ends_on)


def ranges_overlap(
    start_a: date,
    end_a: date | None,
    start_b: date,
    end_b: date | None,
) -> bool:
    return (end_a is None or start_b < end_a) and (end_b is None or start_a < end_b)


def regime_warnings(
    row: RegimeRow,
    next_first_day: date | None,
    balance_groups: Sequence[tuple[date, date | None]],
) -> list[RegimeWarning]:
    warnings: list[RegimeWarning] = []
    if row.seller != SellerKind.AGGREGATOR:
        return warnings
    if (
        row.licence_kind == LicenceKind.UNLICENSED
        and row.purchase_start is not None
        and row.first_day < ten_years_after(row.purchase_start)
    ):
        warnings.append(RegimeWarning.AGGREGATOR_BEFORE_TEN_YEARS)
    if (
        row.licence_kind == LicenceKind.LICENSED
        and row.licence_power_mwe is not None
        and row.licence_power_mwe > 100.0
    ):
        warnings.append(RegimeWarning.AGGREGATOR_OVER_100_MW)
    if any(
        ranges_overlap(row.first_day, next_first_day, starts_on, ends_before)
        for starts_on, ends_before in balance_groups
    ):
        warnings.append(RegimeWarning.AGGREGATOR_WITH_BALANCE_GROUP)
    return warnings


def build_site_sources(site: ConsumptionSiteSpec) -> dict[str, str]:
    sources: dict[str, str] = {"name": ValueSource.DECLARED}
    for attr in (
        "contract_power_kw",
        "same_metering_point",
        "subscriber_group",
        "subscriber_group_other",
        "voltage_level",
        "tariff_time_structure",
        "meter_code",
    ):
        if getattr(site, attr) is not None:
            sources[attr] = ValueSource.DECLARED
    return sources


def build_row_sources(
    row: RegimeRow,
    *,
    grid_level_source: str | None = None,
    seller_source: str | None = None,
) -> dict[str, str]:
    sources: dict[str, str] = {
        "licence_kind": ValueSource.DECLARED,
        "seller": seller_source or ValueSource.DECLARED,
    }
    for attr in (
        "licence_power_mwe",
        "licence_power_mwm",
        "connection_power_mw",
        "aggregator_name",
        "aggregator_code",
        "seller_other",
        "imbalance_cost_share_pct",
        "seller_fee_per_mwh",
        "seller_fee_currency",
        "scheme",
        "scheme_other",
        "scheme_version",
        "has_scheme_addition",
        "scheme_addition",
        "scheme_ends_on",
        "call_letter_reference",
        "call_letter_date",
        "connection_agreement_date",
        "acceptance_date",
        "purchase_start",
        "feeds_consumer_at_connection_point",
    ):
        if getattr(row, attr) is not None:
            sources[attr] = ValueSource.DECLARED
    if row.grid_level is not None:
        sources["grid_level"] = grid_level_source or ValueSource.DECLARED
    return sources


def _with_declared_sites(sites: Sequence[ConsumptionSiteSpec]) -> tuple[ConsumptionSiteSpec, ...]:
    return tuple(
        ConsumptionSiteSpec(
            name=site.name,
            contract_power_kw=site.contract_power_kw,
            same_metering_point=site.same_metering_point,
            subscriber_group=site.subscriber_group,
            subscriber_group_other=site.subscriber_group_other,
            voltage_level=site.voltage_level,
            tariff_time_structure=site.tariff_time_structure,
            meter_code=site.meter_code,
            field_sources=build_site_sources(site),
        )
        for site in sites
    )


def default_unlicensed_grid_level() -> tuple[str, str]:
    return GridLevel.DISTRIBUTION, ValueSource.ASSUMED


def _inherit_unlicensed_grid_level(
    latest: Sequence[RegimeRow], first_day: date, current: RegimeRow | None = None
) -> tuple[str, str]:
    if (
        current is not None
        and current.licence_kind == LicenceKind.UNLICENSED
        and current.grid_level
    ):
        return current.grid_level, current.field_sources.get("grid_level", ValueSource.ASSUMED)
    unlicensed = [row for row in latest if row.licence_kind == LicenceKind.UNLICENSED]
    if unlicensed:
        source_row = in_force(unlicensed, first_day) or min(
            unlicensed, key=lambda row: (abs((row.first_day - first_day).days), row.first_day)
        )
        return (
            source_row.grid_level or GridLevel.DISTRIBUTION,
            source_row.field_sources.get("grid_level", ValueSource.ASSUMED),
        )
    return default_unlicensed_grid_level()


def _keep_omitted[T](
    name: str,
    provided: frozenset[str],
    value: T | None,
    fallback: T | None,
    *,
    applicable: bool = True,
) -> T | None:
    if name in provided:
        return value
    return fallback if applicable else None


def _merge_omitted_fields(
    row: RegimeRow,
    base: RegimeRow | None,
    provided: frozenset[str] | None,
) -> RegimeRow:
    if provided is None or base is None:
        return row
    licensed = row.licence_kind == LicenceKind.LICENSED
    unlicensed = not licensed
    commercial = row.seller in COMMERCIAL_SELLERS
    allowed_schemes = LICENSED_SCHEMES if licensed else UNLICENSED_SCHEMES
    scheme = _keep_omitted(
        "scheme",
        provided,
        row.scheme,
        base.scheme,
        applicable=base.scheme in allowed_schemes,
    )
    scheme_details = scheme in SCHEME_DETAIL_SCHEMES
    has_scheme_addition = _keep_omitted(
        "has_scheme_addition",
        provided,
        row.has_scheme_addition,
        base.has_scheme_addition,
        applicable=scheme is not None and scheme != SchemeKind.MARKET,
    )
    seller_fee_per_mwh = _keep_omitted(
        "seller_fee_per_mwh",
        provided,
        row.seller_fee_per_mwh,
        base.seller_fee_per_mwh,
        applicable=commercial,
    )
    feeds_consumer = _keep_omitted(
        "feeds_consumer_at_connection_point",
        provided,
        row.feeds_consumer_at_connection_point,
        base.feeds_consumer_at_connection_point,
        applicable=unlicensed,
    )
    sites = (
        row.consumption_sites
        if "consumption_sites" in provided
        else (base.consumption_sites if unlicensed and feeds_consumer is True else ())
    )
    return replace(
        row,
        licence_power_mwe=_keep_omitted(
            "licence_power_mwe",
            provided,
            row.licence_power_mwe,
            base.licence_power_mwe,
            applicable=licensed,
        ),
        licence_power_mwm=_keep_omitted(
            "licence_power_mwm",
            provided,
            row.licence_power_mwm,
            base.licence_power_mwm,
            applicable=licensed,
        ),
        connection_power_mw=_keep_omitted(
            "connection_power_mw", provided, row.connection_power_mw, base.connection_power_mw
        ),
        aggregator_name=_keep_omitted(
            "aggregator_name",
            provided,
            row.aggregator_name,
            base.aggregator_name,
            applicable=row.seller == SellerKind.AGGREGATOR,
        ),
        aggregator_code=_keep_omitted(
            "aggregator_code",
            provided,
            row.aggregator_code,
            base.aggregator_code,
            applicable=row.seller == SellerKind.AGGREGATOR,
        ),
        seller_other=_keep_omitted(
            "seller_other",
            provided,
            row.seller_other,
            base.seller_other,
            applicable=row.seller == SellerKind.OTHER,
        ),
        imbalance_cost_share_pct=_keep_omitted(
            "imbalance_cost_share_pct",
            provided,
            row.imbalance_cost_share_pct,
            base.imbalance_cost_share_pct,
            applicable=commercial,
        ),
        seller_fee_per_mwh=seller_fee_per_mwh,
        seller_fee_currency=_keep_omitted(
            "seller_fee_currency",
            provided,
            row.seller_fee_currency,
            base.seller_fee_currency,
            applicable=commercial and seller_fee_per_mwh is not None,
        ),
        scheme=scheme,
        scheme_other=_keep_omitted(
            "scheme_other",
            provided,
            row.scheme_other,
            base.scheme_other,
            applicable=scheme == SchemeKind.OTHER,
        ),
        scheme_version=_keep_omitted(
            "scheme_version",
            provided,
            row.scheme_version,
            base.scheme_version,
            applicable=scheme_details,
        ),
        has_scheme_addition=has_scheme_addition,
        scheme_addition=_keep_omitted(
            "scheme_addition",
            provided,
            row.scheme_addition,
            base.scheme_addition,
            applicable=has_scheme_addition is True,
        ),
        scheme_ends_on=_keep_omitted(
            "scheme_ends_on",
            provided,
            row.scheme_ends_on,
            base.scheme_ends_on,
            applicable=scheme_details,
        ),
        call_letter_reference=_keep_omitted(
            "call_letter_reference",
            provided,
            row.call_letter_reference,
            base.call_letter_reference,
            applicable=unlicensed,
        ),
        call_letter_date=_keep_omitted(
            "call_letter_date",
            provided,
            row.call_letter_date,
            base.call_letter_date,
            applicable=unlicensed,
        ),
        connection_agreement_date=_keep_omitted(
            "connection_agreement_date",
            provided,
            row.connection_agreement_date,
            base.connection_agreement_date,
            applicable=unlicensed,
        ),
        acceptance_date=_keep_omitted(
            "acceptance_date",
            provided,
            row.acceptance_date,
            base.acceptance_date,
            applicable=unlicensed,
        ),
        purchase_start=_keep_omitted(
            "purchase_start",
            provided,
            row.purchase_start,
            base.purchase_start,
            applicable=unlicensed,
        ),
        grid_level=_keep_omitted(
            "grid_level",
            provided,
            row.grid_level,
            base.grid_level,
            applicable=licensed
            and (
                base.licence_kind == LicenceKind.LICENSED
                or base.field_sources.get("grid_level") == ValueSource.DECLARED
            ),
        ),
        feeds_consumer_at_connection_point=feeds_consumer,
        consumption_sites=sites,
    )


def _check_workspace_seller_other(row: RegimeRow) -> None:
    if row.seller == SellerKind.OTHER and not row.seller_other:
        raise DomainError(ErrorCode.INVALID_REQUEST, SELLER_OTHER_REQUIRED, field="seller_other")


def _resolve_workspace_row(
    row: RegimeRow,
    latest: Sequence[RegimeRow],
    *,
    entry: int,
    current: RegimeRow | None = None,
) -> RegimeRow:
    grid_level: str | None
    grid_source: str | None
    if row.licence_kind == LicenceKind.UNLICENSED:
        if row.grid_level is not None:
            raise DomainError(
                ErrorCode.INVALID_REQUEST, UNLICENSED_GRID_LEVEL_REFUSED, field="grid_level"
            )
        grid_level, grid_source = _inherit_unlicensed_grid_level(latest, row.first_day, current)
    else:
        grid_level = row.grid_level
        grid_source = ValueSource.DECLARED if grid_level is not None else None
    sites = _with_declared_sites(row.consumption_sites)
    candidate = RegimeRow(
        entry=entry,
        first_day=row.first_day,
        licence_kind=row.licence_kind,
        seller=row.seller,
        licence_power_mwe=row.licence_power_mwe,
        licence_power_mwm=row.licence_power_mwm,
        connection_power_mw=row.connection_power_mw,
        aggregator_name=row.aggregator_name,
        aggregator_code=row.aggregator_code,
        seller_other=row.seller_other,
        imbalance_cost_share_pct=row.imbalance_cost_share_pct,
        seller_fee_per_mwh=row.seller_fee_per_mwh,
        seller_fee_currency=row.seller_fee_currency,
        scheme=row.scheme,
        scheme_other=row.scheme_other,
        scheme_version=row.scheme_version,
        has_scheme_addition=row.has_scheme_addition,
        scheme_addition=row.scheme_addition,
        scheme_ends_on=row.scheme_ends_on,
        call_letter_reference=row.call_letter_reference,
        call_letter_date=row.call_letter_date,
        connection_agreement_date=row.connection_agreement_date,
        acceptance_date=row.acceptance_date,
        purchase_start=row.purchase_start,
        grid_level=grid_level,
        feeds_consumer_at_connection_point=row.feeds_consumer_at_connection_point,
        consumption_sites=sites,
    )
    return RegimeRow(
        entry=candidate.entry,
        first_day=candidate.first_day,
        licence_kind=candidate.licence_kind,
        seller=candidate.seller,
        licence_power_mwe=candidate.licence_power_mwe,
        licence_power_mwm=candidate.licence_power_mwm,
        connection_power_mw=candidate.connection_power_mw,
        aggregator_name=candidate.aggregator_name,
        aggregator_code=candidate.aggregator_code,
        seller_other=candidate.seller_other,
        imbalance_cost_share_pct=candidate.imbalance_cost_share_pct,
        seller_fee_per_mwh=candidate.seller_fee_per_mwh,
        seller_fee_currency=candidate.seller_fee_currency,
        scheme=candidate.scheme,
        scheme_other=candidate.scheme_other,
        scheme_version=candidate.scheme_version,
        has_scheme_addition=candidate.has_scheme_addition,
        scheme_addition=candidate.scheme_addition,
        scheme_ends_on=candidate.scheme_ends_on,
        call_letter_reference=candidate.call_letter_reference,
        call_letter_date=candidate.call_letter_date,
        connection_agreement_date=candidate.connection_agreement_date,
        acceptance_date=candidate.acceptance_date,
        purchase_start=candidate.purchase_start,
        grid_level=candidate.grid_level,
        feeds_consumer_at_connection_point=candidate.feeds_consumer_at_connection_point,
        consumption_sites=candidate.consumption_sites,
        field_sources=build_row_sources(candidate, grid_level_source=grid_source),
    )


def _check_positive_float(value: float | None, field_name: str) -> None:
    if value is not None and (isinstance(value, bool) or not isfinite(value) or value <= 0):
        raise DomainError(ErrorCode.INVALID_REQUEST, POSITIVE_NUMBER, field=field_name)


def _check_nonnegative_float(value: float | None, field_name: str) -> None:
    if value is not None and (isinstance(value, bool) or not isfinite(value) or value < 0):
        raise DomainError(ErrorCode.INVALID_REQUEST, NONNEGATIVE_NUMBER, field=field_name)


def check_initial_regime(initial: InitialRegime) -> None:
    if initial.licence_kind not in LicenceKind.values:
        raise DomainError(ErrorCode.INVALID_REQUEST, field="licence_kind")
    if initial.licence_kind == LicenceKind.LICENSED:
        if initial.seller not in LICENSED_SELLERS:
            raise DomainError(ErrorCode.INVALID_REQUEST, LICENSED_SELLER_ERROR, field="seller")
        if initial.feeds_consumer_at_connection_point is not None:
            raise DomainError(
                ErrorCode.INVALID_REQUEST,
                UNLICENSED_ONLY_FIELD,
                field="feeds_consumer_at_connection_point",
            )
    else:
        if initial.seller not in UNLICENSED_SELLERS:
            raise DomainError(ErrorCode.INVALID_REQUEST, UNLICENSED_SELLER_ERROR, field="seller")
    cleaned_other = _clean_text(initial.seller_other)
    if initial.seller == SellerKind.OTHER and not cleaned_other:
        raise DomainError(ErrorCode.INVALID_REQUEST, SELLER_OTHER_REQUIRED, field="seller_other")
    if initial.seller != SellerKind.OTHER and cleaned_other is not None:
        raise DomainError(ErrorCode.INVALID_REQUEST, OTHER_SELLER_ONLY_FIELD, field="seller_other")


def _check_single_row(row: RegimeRow) -> None:
    if row.licence_kind not in LicenceKind.values:
        raise DomainError(ErrorCode.INVALID_REQUEST, field="licence_kind")
    if row.licence_kind == LicenceKind.LICENSED:
        if row.seller not in LICENSED_SELLERS:
            raise DomainError(ErrorCode.INVALID_REQUEST, LICENSED_SELLER_ERROR, field="seller")
        if row.scheme is not None and row.scheme not in LICENSED_SCHEMES:
            raise DomainError(ErrorCode.INVALID_REQUEST, LICENSED_SCHEME_ERROR, field="scheme")
        for attr in (
            "call_letter_reference",
            "call_letter_date",
            "connection_agreement_date",
            "acceptance_date",
            "purchase_start",
            "feeds_consumer_at_connection_point",
        ):
            if getattr(row, attr) is not None:
                raise DomainError(ErrorCode.INVALID_REQUEST, UNLICENSED_ONLY_FIELD, field=attr)
        if row.consumption_sites:
            raise DomainError(
                ErrorCode.INVALID_REQUEST, UNLICENSED_ONLY_FIELD, field="consumption_sites"
            )
    else:
        if row.seller not in UNLICENSED_SELLERS:
            raise DomainError(ErrorCode.INVALID_REQUEST, UNLICENSED_SELLER_ERROR, field="seller")
        if row.scheme is not None and row.scheme not in UNLICENSED_SCHEMES:
            raise DomainError(ErrorCode.INVALID_REQUEST, UNLICENSED_SCHEME_ERROR, field="scheme")
        for attr in ("licence_power_mwe", "licence_power_mwm"):
            if getattr(row, attr) is not None:
                raise DomainError(ErrorCode.INVALID_REQUEST, LICENSED_ONLY_FIELD, field=attr)
        if row.consumption_sites and row.feeds_consumer_at_connection_point is not True:
            raise DomainError(
                ErrorCode.INVALID_REQUEST,
                CONSUMPTION_SITES_REQUIRE_FEEDING,
                field="consumption_sites",
            )
        if row.purchase_start is not None and row.purchase_start.year > MAX_PURCHASE_START_YEAR:
            raise DomainError(
                ErrorCode.INVALID_REQUEST, PURCHASE_START_TOO_LATE, field="purchase_start"
            )

    _check_positive_float(row.licence_power_mwe, "licence_power_mwe")
    _check_positive_float(row.licence_power_mwm, "licence_power_mwm")
    _check_nonnegative_float(row.connection_power_mw, "connection_power_mw")

    if row.seller != SellerKind.AGGREGATOR:
        if row.aggregator_name is not None:
            raise DomainError(
                ErrorCode.INVALID_REQUEST, AGGREGATOR_ONLY_FIELD, field="aggregator_name"
            )
        if row.aggregator_code is not None:
            raise DomainError(
                ErrorCode.INVALID_REQUEST, AGGREGATOR_ONLY_FIELD, field="aggregator_code"
            )
    if row.seller != SellerKind.OTHER and row.seller_other is not None:
        raise DomainError(ErrorCode.INVALID_REQUEST, OTHER_SELLER_ONLY_FIELD, field="seller_other")
    if row.seller not in COMMERCIAL_SELLERS:
        for attr in ("imbalance_cost_share_pct", "seller_fee_per_mwh", "seller_fee_currency"):
            if getattr(row, attr) is not None:
                raise DomainError(
                    ErrorCode.INVALID_REQUEST, COMMERCIAL_TERMS_ONLY_FIELD, field=attr
                )
    if row.imbalance_cost_share_pct is not None and not (
        Decimal("0") <= row.imbalance_cost_share_pct <= Decimal("100")
    ):
        raise DomainError(
            ErrorCode.INVALID_REQUEST, PERCENT_RANGE, field="imbalance_cost_share_pct"
        )
    if row.seller_fee_per_mwh is not None:
        if (
            not row.seller_fee_per_mwh.is_finite()
            or row.seller_fee_per_mwh < Decimal("0")
            or row.seller_fee_per_mwh >= MAX_SELLER_FEE_PER_MWH
        ):
            raise DomainError(
                ErrorCode.INVALID_REQUEST, NONNEGATIVE_NUMBER, field="seller_fee_per_mwh"
            )
        if (
            row.seller_fee_currency is None
            or len(row.seller_fee_currency) != 3
            or not row.seller_fee_currency.isascii()
            or not row.seller_fee_currency.isalpha()
            or not row.seller_fee_currency.isupper()
        ):
            raise DomainError(
                ErrorCode.INVALID_REQUEST, FEE_CURRENCY_REQUIRED, field="seller_fee_currency"
            )
    elif row.seller_fee_currency is not None:
        raise DomainError(
            ErrorCode.INVALID_REQUEST, FEE_CURRENCY_WITHOUT_FEE, field="seller_fee_currency"
        )

    if row.scheme != SchemeKind.OTHER and row.scheme_other is not None:
        raise DomainError(ErrorCode.INVALID_REQUEST, OTHER_SCHEME_ONLY_FIELD, field="scheme_other")
    if row.scheme not in SCHEME_DETAIL_SCHEMES:
        if row.scheme_version is not None:
            raise DomainError(
                ErrorCode.INVALID_REQUEST, SCHEME_DETAIL_ONLY_FIELD, field="scheme_version"
            )
        if row.scheme_ends_on is not None:
            raise DomainError(
                ErrorCode.INVALID_REQUEST, SCHEME_DETAIL_ONLY_FIELD, field="scheme_ends_on"
            )
    if (
        row.scheme is None or row.scheme == SchemeKind.MARKET
    ) and row.has_scheme_addition is not None:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            SCHEME_ADDITION_SCHEME_REQUIRED,
            field="has_scheme_addition",
        )
    if row.has_scheme_addition is not True and row.scheme_addition is not None:
        raise DomainError(
            ErrorCode.INVALID_REQUEST, SCHEME_ADDITION_REQUIRES_FLAG, field="scheme_addition"
        )
    if row.grid_level is not None and row.grid_level not in GridLevel.values:
        raise DomainError(ErrorCode.INVALID_REQUEST, field="grid_level")

    if len(row.consumption_sites) > MAX_CONSUMPTION_SITES:
        raise DomainError(ErrorCode.INVALID_REQUEST, field="consumption_sites")
    for idx, site in enumerate(row.consumption_sites):
        if not site.name:
            raise DomainError(
                ErrorCode.INVALID_REQUEST, SITE_NAME_REQUIRED, field=f"consumption_sites.{idx}.name"
            )
        _check_positive_float(site.contract_power_kw, f"consumption_sites.{idx}.contract_power_kw")
        if (
            site.subscriber_group is not None
            and site.subscriber_group not in SubscriberGroup.values
        ):
            raise DomainError(
                ErrorCode.INVALID_REQUEST, field=f"consumption_sites.{idx}.subscriber_group"
            )
        if (
            site.subscriber_group != SubscriberGroup.OTHER
            and site.subscriber_group_other is not None
        ):
            raise DomainError(
                ErrorCode.INVALID_REQUEST,
                OTHER_GROUP_ONLY_FIELD,
                field=f"consumption_sites.{idx}.subscriber_group_other",
            )
        if site.voltage_level is not None and site.voltage_level not in VoltageLevel.values:
            raise DomainError(
                ErrorCode.INVALID_REQUEST, field=f"consumption_sites.{idx}.voltage_level"
            )
        if (
            site.tariff_time_structure is not None
            and site.tariff_time_structure not in TariffTimeStructure.values
        ):
            raise DomainError(
                ErrorCode.INVALID_REQUEST, field=f"consumption_sites.{idx}.tariff_time_structure"
            )


def check_regime_rows(
    rows: Sequence[RegimeRow],
    today: date,
    changed_entry: int | None = None,
    *,
    day_field: str = "first_day",
) -> None:
    ordered = sorted(rows, key=lambda entry: entry.first_day)
    if not ordered or ordered[0].first_day > today:
        raise DomainError(ErrorCode.INVALID_REQUEST, EARLIER_DAY, field=day_field)
    for row in ordered:
        _check_single_row(row)
    for previous, row in pairwise(ordered):
        if previous.first_day == row.first_day:
            conflicting_entry = row.entry if previous.entry == changed_entry else previous.entry
            raise DomainError(
                ErrorCode.INVALID_REQUEST,
                DUPLICATE_DAY,
                field="first_day",
                details={"entry": conflicting_entry},
            )
    for previous, row in pairwise(ordered):
        if previous.values == row.values:
            message = EQUAL_AFTER if previous.entry == changed_entry else EQUAL_BEFORE
            raise DomainError(ErrorCode.INVALID_REQUEST, message, field="seller")


def _neighbours(rows: Sequence[RegimeRow], entry: int) -> tuple[RegimeRow | None, RegimeRow | None]:
    index = next(index for index, row in enumerate(rows) if row.entry == entry)
    before = rows[index - 1] if index else None
    after = rows[index + 1] if index + 1 < len(rows) else None
    return before, after


def regime_rows_subquery(regime_id: OuterRef) -> ArraySubquery:
    sites = (
        PlantConsumptionSite.objects.filter(regime_row_id=OuterRef("pk"))
        .order_by("position")
        .values(
            item=JSONObject(
                position=F("position"),
                name=F("name"),
                contract_power_kw=F("contract_power_kw"),
                same_metering_point=F("same_metering_point"),
                subscriber_group=F("subscriber_group"),
                subscriber_group_other=F("subscriber_group_other"),
                voltage_level=F("voltage_level"),
                tariff_time_structure=F("tariff_time_structure"),
                meter_code=F("meter_code"),
                field_sources=F("field_sources"),
            )
        )
    )
    rows = (
        PlantRegimeRow.objects.filter(regime_id=regime_id)
        .order_by("first_day")
        .values(
            item=JSONObject(
                entry=F("entry"),
                first_day=F("first_day"),
                licence_kind=F("licence_kind"),
                licence_power_mwe=F("licence_power_mwe"),
                licence_power_mwm=F("licence_power_mwm"),
                connection_power_mw=F("connection_power_mw"),
                seller=F("seller"),
                aggregator_name=F("aggregator_name"),
                aggregator_code=F("aggregator_code"),
                seller_other=F("seller_other"),
                imbalance_cost_share_pct=Cast("imbalance_cost_share_pct", TextField()),
                seller_fee_per_mwh=Cast("seller_fee_per_mwh", TextField()),
                seller_fee_currency=F("seller_fee_currency"),
                scheme=F("scheme"),
                scheme_other=F("scheme_other"),
                scheme_version=F("scheme_version"),
                has_scheme_addition=F("has_scheme_addition"),
                scheme_addition=F("scheme_addition"),
                scheme_ends_on=F("scheme_ends_on"),
                call_letter_reference=F("call_letter_reference"),
                call_letter_date=F("call_letter_date"),
                connection_agreement_date=F("connection_agreement_date"),
                acceptance_date=F("acceptance_date"),
                purchase_start=F("purchase_start"),
                grid_level=F("grid_level"),
                feeds_consumer_at_connection_point=F("feeds_consumer_at_connection_point"),
                field_sources=F("field_sources"),
                consumption_sites=ArraySubquery(sites),
            )
        )
    )
    return ArraySubquery(rows)


def with_latest_regime(plants: QuerySet[Plant]) -> QuerySet[Plant]:
    rows = regime_rows_subquery(OuterRef("pk"))
    revision = (
        PlantRegime.objects.filter(plant_id=OuterRef("pk"))
        .order_by("-revision")
        .values(item=JSONObject(revision=F("revision"), rows=rows))[:1]
    )
    active_groups = (
        BalanceGroupMembership.objects.filter(
            tenant_id=OuterRef("region__tenant_id"),
            revoked_at__isnull=True,
        )
        .order_by("starts_on", "pk")
        .values(item=JSONObject(starts_on=F("starts_on"), ends_before=F("ends_before")))
    )
    return plants.annotate(
        regime_version=Subquery(revision),
        tenant_balance_groups=ArraySubquery(active_groups),
    )


def _opt_date(value: str | None) -> date | None:
    return date.fromisoformat(value) if value is not None else None


def _opt_decimal(value: str | None) -> Decimal | None:
    return Decimal(value) if value is not None else None


def decode_regime_rows(rows: Sequence[RegimeRowJSON]) -> tuple[RegimeRow, ...]:
    return tuple(
        RegimeRow(
            entry=row["entry"],
            first_day=date.fromisoformat(row["first_day"]),
            licence_kind=row["licence_kind"],
            licence_power_mwe=row["licence_power_mwe"],
            licence_power_mwm=row["licence_power_mwm"],
            connection_power_mw=row["connection_power_mw"],
            seller=row["seller"],
            aggregator_name=row["aggregator_name"],
            aggregator_code=row["aggregator_code"],
            seller_other=row["seller_other"],
            imbalance_cost_share_pct=_opt_decimal(row["imbalance_cost_share_pct"]),
            seller_fee_per_mwh=_opt_decimal(row["seller_fee_per_mwh"]),
            seller_fee_currency=row["seller_fee_currency"],
            scheme=row["scheme"],
            scheme_other=row["scheme_other"],
            scheme_version=row["scheme_version"],
            has_scheme_addition=row["has_scheme_addition"],
            scheme_addition=row["scheme_addition"],
            scheme_ends_on=_opt_date(row["scheme_ends_on"]),
            call_letter_reference=row["call_letter_reference"],
            call_letter_date=_opt_date(row["call_letter_date"]),
            connection_agreement_date=_opt_date(row["connection_agreement_date"]),
            acceptance_date=_opt_date(row["acceptance_date"]),
            purchase_start=_opt_date(row["purchase_start"]),
            grid_level=row["grid_level"],
            feeds_consumer_at_connection_point=row["feeds_consumer_at_connection_point"],
            consumption_sites=tuple(
                ConsumptionSiteSpec(
                    name=site["name"],
                    contract_power_kw=site["contract_power_kw"],
                    same_metering_point=site["same_metering_point"],
                    subscriber_group=site["subscriber_group"],
                    subscriber_group_other=site["subscriber_group_other"],
                    voltage_level=site["voltage_level"],
                    tariff_time_structure=site["tariff_time_structure"],
                    meter_code=site["meter_code"],
                    field_sources=site["field_sources"],
                )
                for site in row["consumption_sites"]
            ),
            field_sources=row["field_sources"],
        )
        for row in rows
    )


def regime_rows(regime: PlantRegime) -> tuple[RegimeRow, ...]:
    return tuple(
        RegimeRow(
            entry=row.entry,
            first_day=row.first_day,
            licence_kind=row.licence_kind,
            licence_power_mwe=row.licence_power_mwe,
            licence_power_mwm=row.licence_power_mwm,
            connection_power_mw=row.connection_power_mw,
            seller=row.seller,
            aggregator_name=row.aggregator_name,
            aggregator_code=row.aggregator_code,
            seller_other=row.seller_other,
            imbalance_cost_share_pct=row.imbalance_cost_share_pct,
            seller_fee_per_mwh=row.seller_fee_per_mwh,
            seller_fee_currency=row.seller_fee_currency,
            scheme=row.scheme,
            scheme_other=row.scheme_other,
            scheme_version=row.scheme_version,
            has_scheme_addition=row.has_scheme_addition,
            scheme_addition=row.scheme_addition,
            scheme_ends_on=row.scheme_ends_on,
            call_letter_reference=row.call_letter_reference,
            call_letter_date=row.call_letter_date,
            connection_agreement_date=row.connection_agreement_date,
            acceptance_date=row.acceptance_date,
            purchase_start=row.purchase_start,
            grid_level=row.grid_level,
            feeds_consumer_at_connection_point=row.feeds_consumer_at_connection_point,
            consumption_sites=tuple(
                ConsumptionSiteSpec(
                    name=site.name,
                    contract_power_kw=site.contract_power_kw,
                    same_metering_point=site.same_metering_point,
                    subscriber_group=site.subscriber_group,
                    subscriber_group_other=site.subscriber_group_other,
                    voltage_level=site.voltage_level,
                    tariff_time_structure=site.tariff_time_structure,
                    meter_code=site.meter_code,
                    field_sources=site.field_sources,
                )
                for site in row.consumption_sites.all()
            ),
            field_sources=row.field_sources,
        )
        for row in regime.rows.all()
    )


def latest_regime(plant_id: int) -> PlantRegime | None:
    return (
        PlantRegime.objects.filter(plant_id=plant_id)
        .order_by("-revision")
        .prefetch_related("rows__consumption_sites")
        .first()
    )


def plant_regime(plant: Plant) -> tuple[int, tuple[RegimeRow, ...]] | None:
    if hasattr(plant, "regime_version"):
        version = plant.regime_version
        if version is None:
            return None
        return version["revision"], decode_regime_rows(version["rows"])
    regime = latest_regime(plant.pk)
    if regime is None:
        return None
    return regime.revision, regime_rows(regime)


def plant_balance_groups(plant: Plant) -> tuple[tuple[date, date | None], ...]:
    if hasattr(plant, "tenant_balance_groups"):
        raw: Sequence[BalanceGroupRangeJSON] = plant.tenant_balance_groups or ()
        return tuple(
            (date.fromisoformat(item["starts_on"]), _opt_date(item["ends_before"])) for item in raw
        )
    return tuple(
        BalanceGroupMembership.objects.filter(
            tenant_id=plant.region.tenant_id, revoked_at__isnull=True
        )
        .order_by("starts_on", "pk")
        .values_list("starts_on", "ends_before")
    )


def regime_details(row: RegimeRow) -> dict[str, object]:
    return {
        "first_day": row.first_day.isoformat(),
        "licence_kind": row.licence_kind,
        "licence_power_mwe": without_negative_zero(row.licence_power_mwe),
        "licence_power_mwm": without_negative_zero(row.licence_power_mwm),
        "connection_power_mw": without_negative_zero(row.connection_power_mw),
        "seller": row.seller,
        "aggregator_name": row.aggregator_name,
        "aggregator_code": row.aggregator_code,
        "seller_other": row.seller_other,
        "imbalance_cost_share_pct": (
            f"{row.imbalance_cost_share_pct:.4f}"
            if row.imbalance_cost_share_pct is not None
            else None
        ),
        "seller_fee_per_mwh": (
            f"{row.seller_fee_per_mwh:.6f}" if row.seller_fee_per_mwh is not None else None
        ),
        "seller_fee_currency": row.seller_fee_currency,
        "scheme": row.scheme,
        "scheme_other": row.scheme_other,
        "scheme_version": row.scheme_version,
        "has_scheme_addition": row.has_scheme_addition,
        "scheme_addition": row.scheme_addition,
        "scheme_ends_on": row.scheme_ends_on.isoformat() if row.scheme_ends_on else None,
        "call_letter_reference": row.call_letter_reference,
        "call_letter_date": row.call_letter_date.isoformat() if row.call_letter_date else None,
        "connection_agreement_date": (
            row.connection_agreement_date.isoformat() if row.connection_agreement_date else None
        ),
        "acceptance_date": row.acceptance_date.isoformat() if row.acceptance_date else None,
        "purchase_start": row.purchase_start.isoformat() if row.purchase_start else None,
        "grid_level": row.grid_level,
        "feeds_consumer_at_connection_point": row.feeds_consumer_at_connection_point,
        "consumption_sites": [
            {
                "position": position,
                "name": site.name,
                "contract_power_kw": without_negative_zero(site.contract_power_kw),
                "same_metering_point": site.same_metering_point,
                "subscriber_group": site.subscriber_group,
                "subscriber_group_other": site.subscriber_group_other,
                "voltage_level": site.voltage_level,
                "tariff_time_structure": site.tariff_time_structure,
                "meter_code": site.meter_code,
                "field_sources": dict(site.field_sources),
            }
            for position, site in enumerate(row.consumption_sites, start=1)
        ],
        "field_sources": dict(row.field_sources),
    }


def regime_origin(access: WorkspaceAccess) -> RegimeOrigin:
    return RegimeOrigin.PLATFORM if isinstance(access, Platform) else RegimeOrigin.WORKSPACE


def record_regime(
    plant: Plant,
    rows: Sequence[RegimeRow],
    *,
    actor: User,
    origin: RegimeOrigin,
    revision: int,
    recorded_at: datetime,
) -> PlantRegime:
    with transaction.atomic():
        regime = PlantRegime.objects.create(
            plant=plant,
            revision=revision,
            recorded_at=recorded_at,
            actor=actor,
            origin=origin,
        )
        stored_rows = PlantRegimeRow.objects.bulk_create(
            PlantRegimeRow(
                regime=regime,
                plant=plant,
                entry=row.entry,
                first_day=row.first_day,
                licence_kind=row.licence_kind,
                licence_power_mwe=row.licence_power_mwe,
                licence_power_mwm=row.licence_power_mwm,
                connection_power_mw=row.connection_power_mw,
                seller=row.seller,
                aggregator_name=row.aggregator_name,
                aggregator_code=row.aggregator_code,
                seller_other=row.seller_other,
                imbalance_cost_share_pct=row.imbalance_cost_share_pct,
                seller_fee_per_mwh=row.seller_fee_per_mwh,
                seller_fee_currency=row.seller_fee_currency,
                scheme=row.scheme,
                scheme_other=row.scheme_other,
                scheme_version=row.scheme_version,
                has_scheme_addition=row.has_scheme_addition,
                scheme_addition=row.scheme_addition,
                scheme_ends_on=row.scheme_ends_on,
                call_letter_reference=row.call_letter_reference,
                call_letter_date=row.call_letter_date,
                connection_agreement_date=row.connection_agreement_date,
                acceptance_date=row.acceptance_date,
                purchase_start=row.purchase_start,
                grid_level=row.grid_level,
                feeds_consumer_at_connection_point=row.feeds_consumer_at_connection_point,
                field_sources=dict(row.field_sources),
            )
            for row in rows
        )
        sites = [
            PlantConsumptionSite(
                regime_row=stored_row,
                plant=plant,
                position=position,
                name=site.name,
                contract_power_kw=site.contract_power_kw,
                same_metering_point=site.same_metering_point,
                subscriber_group=site.subscriber_group,
                subscriber_group_other=site.subscriber_group_other,
                voltage_level=site.voltage_level,
                tariff_time_structure=site.tariff_time_structure,
                meter_code=site.meter_code,
                field_sources=dict(site.field_sources),
            )
            for stored_row, row in zip(stored_rows, rows, strict=True)
            for position, site in enumerate(row.consumption_sites, start=1)
        ]
        if sites:
            PlantConsumptionSite.objects.bulk_create(sites)
    return regime


def declare_initial_regime(
    actor: User,
    plant: Plant,
    region: Region,
    initial: InitialRegime,
    production_start: date,
    *,
    origin: RegimeOrigin,
) -> PlantRegime:
    check_initial_regime(initial)
    now = timezone.now()
    today = local_day(now, region.timezone)
    if initial.licence_kind == LicenceKind.UNLICENSED:
        grid_level: str | None
        grid_source: str | None
        grid_level, grid_source = default_unlicensed_grid_level()
    else:
        grid_level, grid_source = None, None
    row = RegimeRow(
        entry=1,
        first_day=production_start,
        licence_kind=initial.licence_kind,
        seller=initial.seller,
        seller_other=initial.seller_other,
        grid_level=grid_level,
        feeds_consumer_at_connection_point=initial.feeds_consumer_at_connection_point,
    )
    row = RegimeRow(
        entry=row.entry,
        first_day=row.first_day,
        licence_kind=row.licence_kind,
        seller=row.seller,
        seller_other=row.seller_other,
        grid_level=row.grid_level,
        feeds_consumer_at_connection_point=row.feeds_consumer_at_connection_point,
        field_sources=build_row_sources(
            row, grid_level_source=grid_source, seller_source=initial.seller_source
        ),
    )
    check_regime_rows([row], today)
    return record_regime(
        plant,
        [row],
        actor=actor,
        origin=origin,
        revision=1,
        recorded_at=now,
    )


def _hydrated_plant(plant_id: int) -> Plant:
    return (
        with_latest_regime(with_latest_capacity(Plant.objects.filter(pk=plant_id)))
        .select_related("current_configuration", "submission", "region", "epiasconnection")
        .get()
    )


def save_regime(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    expected_revision: int | None,
    operation: RegimeOperation,
) -> Plant:
    with transaction.atomic():
        actor = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN).user
        region = Region.objects.active().select_for_update().get(pk=region_id, tenant_id=tenant_id)
        if region.status == RegionStatus.SUSPENDED:
            raise DomainError(
                ErrorCode.PLANT_EDIT_BLOCKED,
                _("Pyracast suspended this plant, so its technical details cannot be changed."),
            )
        plant = (
            Plant.objects.select_for_update(of=("self",))
            .select_related("submission", "current_configuration", "region")
            .get(pk=plant_id, region=region)
        )
        record = declaration(plant)
        if record is None:
            raise DomainError(ErrorCode.CONFIGURATION_UNAVAILABLE)
        now = timezone.now()
        today = local_day(now, region.timezone)
        latest = latest_regime(plant.pk)
        latest_rows = regime_rows(latest) if latest is not None else ()

        if expected_revision is None:
            if not isinstance(operation, AddRegime):
                raise DomainError(ErrorCode.INVALID_REQUEST, field="revision")
            next_entry = (
                PlantRegimeRow.objects.filter(plant=plant).aggregate(last=Max("entry"))["last"] or 0
            ) + 1
            resolved = _resolve_workspace_row(operation.row, latest_rows, entry=next_entry)
            _check_workspace_seller_other(resolved)
            existing = next((r for r in latest_rows if r.first_day == resolved.first_day), None)
            if (
                latest is not None
                and latest.revision == 1
                and len(latest_rows) == 1
                and existing is not None
                and existing.values == resolved.values
            ):
                return _hydrated_plant(plant.pk)
            if latest is not None:
                raise RegimeConflictError(_hydrated_plant(plant.pk))
            result = [resolved]
            changed_entry = resolved.entry
            op_name = "add"
        else:
            if latest is None:
                raise RegimeConflictError(_hydrated_plant(plant.pk))
            base_regime = (
                PlantRegime.objects.filter(plant=plant, revision=expected_revision)
                .prefetch_related("rows__consumption_sites")
                .first()
            )
            if base_regime is None:
                raise DomainError(ErrorCode.INVALID_REQUEST, field="revision")
            base_rows = regime_rows(base_regime)

            if isinstance(operation, AddRegime):
                next_entry = (
                    PlantRegimeRow.objects.filter(plant=plant).aggregate(last=Max("entry"))["last"]
                    or 0
                ) + 1
                base_in_force = in_force(base_rows, operation.row.first_day)
                merged = _merge_omitted_fields(
                    operation.row,
                    base_in_force,
                    operation.provided,
                )
                resolved = _resolve_workspace_row(merged, latest_rows, entry=next_entry)
                _check_workspace_seller_other(resolved)
                if (
                    operation.row.licence_kind == LicenceKind.UNLICENSED
                    and _inherit_unlicensed_grid_level(base_rows, operation.row.first_day)
                    != (resolved.grid_level, resolved.field_sources.get("grid_level"))
                ):
                    raise RegimeConflictError(_hydrated_plant(plant.pk))
                existing = next((r for r in latest_rows if r.first_day == resolved.first_day), None)
                if existing is not None and existing.values == resolved.values:
                    return _hydrated_plant(plant.pk)
                if in_force(latest_rows, operation.row.first_day) != base_in_force:
                    raise RegimeConflictError(_hydrated_plant(plant.pk))
                result = [*latest_rows, resolved]
                changed_entry = resolved.entry
                op_name = "add"
            elif isinstance(operation, CorrectRegime):
                entry = operation.row.entry
                original = next((r for r in base_rows if r.entry == entry), None)
                current = next((r for r in latest_rows if r.entry == entry), None)
                if original is None:
                    raise DomainError(ErrorCode.INVALID_REQUEST, field="entry")
                if current is None:
                    raise RegimeConflictError(_hydrated_plant(plant.pk))
                merged = _merge_omitted_fields(operation.row, original, operation.provided)
                resolved = _resolve_workspace_row(merged, latest_rows, entry=entry, current=current)
                _check_workspace_seller_other(resolved)
                if current.first_day == resolved.first_day and current.values == resolved.values:
                    return _hydrated_plant(plant.pk)
                if current != original:
                    raise RegimeConflictError(_hydrated_plant(plant.pk))
                if (
                    operation.row.licence_kind == LicenceKind.UNLICENSED
                    and _inherit_unlicensed_grid_level(base_rows, operation.row.first_day, original)
                    != (resolved.grid_level, resolved.field_sources.get("grid_level"))
                ):
                    raise RegimeConflictError(_hydrated_plant(plant.pk))
                result = [resolved if r.entry == entry else r for r in latest_rows]
                changed_entry = entry
                op_name = "correct"
            else:
                entry = operation.entry
                original = next((r for r in base_rows if r.entry == entry), None)
                current = next((r for r in latest_rows if r.entry == entry), None)
                if original is None:
                    raise DomainError(ErrorCode.INVALID_REQUEST, field="entry")
                if current is None:
                    return _hydrated_plant(plant.pk)
                if current != original:
                    raise RegimeConflictError(_hydrated_plant(plant.pk))
                before, after = _neighbours(latest_rows, entry)
                shown = _neighbours(base_rows, entry)
                if (before, after) != shown:
                    raise RegimeConflictError(_hydrated_plant(plant.pk))
                result = [r for r in latest_rows if r.entry != entry]
                if in_force(result, today) is None:
                    raise DomainError(ErrorCode.INVALID_REQUEST, DELETE_CURRENT, field="entry")
                if before is not None and after is not None and before.values == after.values:
                    result.remove(after)
                changed_entry = entry
                op_name = "delete"

        check_regime_rows(result, today, changed_entry)
        ordered = sorted(result, key=lambda r: r.first_day)
        new_revision = (latest.revision + 1) if latest is not None else 1
        origin = regime_origin(access)
        record_regime(
            plant,
            ordered,
            actor=actor,
            origin=origin,
            revision=new_revision,
            recorded_at=now,
        )
        record_plant_event(
            plant_id=plant.pk,
            actor=actor,
            action=PlantEventAction.REGIME_CHANGED,
            details={
                "revision": new_revision,
                "operation": op_name,
                "origin": origin.value,
                "row_count": len(ordered),
            },
        )
    return _hydrated_plant(plant.pk)


def _with_declared_grid_level(row: RegimeRow, grid_level: str) -> RegimeRow:
    return replace(
        row,
        grid_level=grid_level,
        field_sources={**row.field_sources, "grid_level": ValueSource.DECLARED},
    )


def correct_unlicensed_grid_level(
    actor: User,
    plant_id: int,
    *,
    expected_revision: int,
    entry: int,
    grid_level: str,
) -> bool:
    require_platform_admin(actor)
    if grid_level not in GridLevel.values:
        raise DomainError(ErrorCode.INVALID_REQUEST, field="grid_level")
    with transaction.atomic():
        region_id = Plant.objects.filter(pk=plant_id).values_list("region_id", flat=True).get()
        region = Region.objects.active().select_for_update().get(pk=region_id)
        plant = (
            Plant.objects.select_for_update(of=("self",))
            .select_related("submission", "current_configuration", "region")
            .get(pk=plant_id, region=region)
        )
        latest = latest_regime(plant.pk)
        if latest is None:
            raise RegimeConflictError(_hydrated_plant(plant.pk))
        rows = regime_rows(latest)
        if latest.revision != expected_revision:
            base_regime = (
                PlantRegime.objects.filter(plant=plant, revision=expected_revision)
                .prefetch_related("rows__consumption_sites")
                .first()
                if (
                    latest.revision == expected_revision + 1
                    and latest.origin == RegimeOrigin.PLATFORM
                    and latest.actor_id == actor.pk
                )
                else None
            )
            if base_regime is not None:
                base_rows = regime_rows(base_regime)
                base_target = next((r for r in base_rows if r.entry == entry), None)
                if (
                    base_target is not None
                    and base_target.licence_kind == LicenceKind.UNLICENSED
                    and rows
                    == tuple(
                        _with_declared_grid_level(r, grid_level) if r.entry == entry else r
                        for r in base_rows
                    )
                ):
                    return False
            raise RegimeConflictError(_hydrated_plant(plant.pk))
        target = next((r for r in rows if r.entry == entry), None)
        if target is None:
            raise DomainError(ErrorCode.INVALID_REQUEST, field="entry")
        if target.licence_kind != LicenceKind.UNLICENSED:
            raise DomainError(ErrorCode.INVALID_REQUEST, UNLICENSED_ROW_REQUIRED, field="entry")
        if (
            target.grid_level == grid_level
            and target.field_sources.get("grid_level") == ValueSource.DECLARED
        ):
            return False
        updated_row = _with_declared_grid_level(target, grid_level)
        new_rows = [updated_row if r.entry == entry else r for r in rows]
        new_revision = latest.revision + 1
        now = timezone.now()
        record_regime(
            plant,
            new_rows,
            actor=actor,
            origin=RegimeOrigin.PLATFORM,
            revision=new_revision,
            recorded_at=now,
        )
        record_plant_event(
            plant_id=plant.pk,
            actor=actor,
            action=PlantEventAction.REGIME_CHANGED,
            details={
                "revision": new_revision,
                "operation": "correct_grid_level",
                "origin": RegimeOrigin.PLATFORM.value,
                "row_count": len(new_rows),
            },
        )
    return True


def record_regime_evidence(
    actor: User,
    plant_id: int,
    *,
    kind: str,
    reference: str,
    note: str = "",
) -> PlantRegimeEvidence:
    require_platform_admin(actor)
    if kind not in RegimeEvidenceKind.values:
        raise DomainError(ErrorCode.INVALID_REQUEST, field="kind")
    cleaned_reference = reference.strip()
    if not cleaned_reference:
        raise DomainError(ErrorCode.INVALID_REQUEST, EVIDENCE_REFERENCE_REQUIRED, field="reference")
    cleaned_note = note.strip()
    with transaction.atomic():
        region_id = Plant.objects.filter(pk=plant_id).values_list("region_id", flat=True).get()
        region = Region.objects.active().select_for_update().get(pk=region_id)
        plant = Plant.objects.select_for_update(of=("self",)).get(pk=plant_id, region=region)
        evidence = PlantRegimeEvidence.objects.create(
            plant=plant,
            kind=kind,
            reference=cleaned_reference,
            note=cleaned_note,
            checked_by=actor,
            checked_at=timezone.now(),
        )
        record_plant_event(
            plant_id=plant.pk,
            actor=actor,
            action=PlantEventAction.REGIME_EVIDENCE_RECORDED,
            details={
                "evidence_id": evidence.pk,
                "kind": evidence.kind,
                "reference": evidence.reference,
            },
        )
    return evidence
