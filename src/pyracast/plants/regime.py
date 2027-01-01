from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
from datetime import date, datetime
from decimal import Decimal
from itertools import pairwise
from math import isfinite
from typing import TYPE_CHECKING, Any, Literal, TypedDict

from django.contrib.auth.models import User
from django.contrib.postgres.expressions import ArraySubquery
from django.db import models, transaction
from django.db.models import F, Max, OuterRef, QuerySet, Subquery
from django.db.models.functions import Cast, JSONObject
from django.utils import timezone
from django.utils.formats import number_format
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from pyracast.accounts.authorization import (
    Platform,
    WorkspaceAccess,
    authorize_change,
    require_platform_admin,
)
from pyracast.accounts.models import WorkspaceRole
from pyracast.errors import ENTER_A_VALUE, ConflictError, DomainError, ErrorCode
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
    GridLevel,
    LicenceKind,
    Plant,
    PlantEventAction,
    PlantRegime,
    PlantRegimeEvidence,
    PlantRegimeRow,
    RegimeEvidenceKind,
    RegimeOrigin,
    SchemeKind,
    SellerKind,
    SupportPriceUnit,
    ValueSource,
)
from pyracast.plants.parameters import declaration, without_negative_zero
from pyracast.regions.models import Region, RegionStatus

if TYPE_CHECKING:
    from django_stubs_ext import StrPromise

MAX_PURCHASE_START_YEAR = date.max.year - 10

LICENSED_SELLERS = frozenset({SellerKind.SELF, SellerKind.AGGREGATOR, SellerKind.OTHER})
UNLICENSED_SELLERS = frozenset(
    {SellerKind.INCUMBENT_SUPPLIER, SellerKind.AGGREGATOR, SellerKind.NONE, SellerKind.OTHER}
)
LICENSED_SCHEMES = frozenset(
    {SchemeKind.MARKET, SchemeKind.YEKDEM, SchemeKind.YEKA, SchemeKind.OTHER}
)
UNLICENSED_SCHEMES = frozenset({SchemeKind.UNLICENSED_PURCHASE, SchemeKind.OTHER})
FIXED_PRICE_SCHEMES = frozenset({SchemeKind.YEKDEM, SchemeKind.YEKA})
ENDING_SCHEMES = frozenset({SchemeKind.YEKDEM, SchemeKind.YEKA, SchemeKind.OTHER})
SUPPORT_PRICE_FIELDS = frozenset({"support_price", "support_price_unit"})
# Wide on purpose: they only catch an amount entered in the other unit, such as 13.3 TL/MWh.
SUPPORT_PRICE_RANGES: Mapping[str, tuple[int, int]] = {
    SupportPriceUnit.US_CENT_KWH: (1, 50),
    SupportPriceUnit.TL_MWH: (100, 50_000),
}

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
SELLER_REQUIRED = _("Choose who sells the electricity.")
OTHER_SELLER_ONLY_FIELD = _("This field applies only when seller is Other.")
SELLER_OTHER_REQUIRED = _("Describe who sells the electricity.")
ENDING_SCHEME_ONLY_FIELD = _("This field applies only to YEKDEM, YEKA or Other schemes.")
SUPPORT_PRICE_ONLY_FIELD = _("This field applies only while YEKDEM or YEKA support runs.")
SUPPORT_PRICE_UNIT_REQUIRED = _("Choose the unit of the price.")
POSITIVE_NUMBER = _("Enter a value above 0.")
NONNEGATIVE_NUMBER = _("Enter 0 or a higher value.")
EVIDENCE_REFERENCE_REQUIRED = _("Enter the document or registry reference you checked.")
UNLICENSED_ROW_REQUIRED = _("Only an unlicensed regime row can have its grid level corrected.")
NO_SUPPORT_ON_DAY = _("The plant has no YEKDEM or YEKA support recorded on this day.")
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
    connection_power_mw: float | None = None
    seller_source: str = ValueSource.DECLARED
    scheme: str | None = None
    scheme_ends_on: date | None = None


@dataclass(frozen=True)
class RegimeRow:
    entry: int
    first_day: date
    licence_kind: str
    seller: str
    licence_power_mwe: float | None = None
    connection_power_mw: float | None = None
    seller_other: str | None = None
    scheme: str | None = None
    scheme_ends_on: date | None = None
    support_price: Decimal | None = None
    support_price_unit: str | None = None
    purchase_start: date | None = None
    grid_level: str | None = None
    feeds_consumer_at_connection_point: bool | None = None
    field_sources: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for attr in ("licence_power_mwe", "connection_power_mw"):
            object.__setattr__(self, attr, without_negative_zero(getattr(self, attr)))
        object.__setattr__(self, "seller_other", _clean_text(self.seller_other))
        object.__setattr__(self, "field_sources", dict(sorted(self.field_sources.items())))

    @property
    def values(self) -> tuple[object, ...]:
        return tuple(
            getattr(self, item.name)
            for item in fields(self)
            if item.name not in ("entry", "first_day")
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


class RegimeRowJSON(TypedDict):
    entry: int
    first_day: str
    licence_kind: str
    licence_power_mwe: float | None
    connection_power_mw: float | None
    seller: str
    seller_other: str | None
    scheme: str | None
    scheme_ends_on: str | None
    support_price: str | None
    support_price_unit: str | None
    purchase_start: str | None
    grid_level: str | None
    feeds_consumer_at_connection_point: bool | None
    field_sources: dict[str, str]


class RegimeConflictError(ConflictError):
    def __init__(self, plant: Plant) -> None:
        super().__init__(ErrorCode.REGIME_ENTRY_CHANGED)
        self.current = plant


def paid_market_price(rows: Sequence[RegimeRow], day: date) -> bool | None:
    """Whether the plant earns the market price; None if it is licensed but its pay is not known."""
    # Business rule: support ends by itself after its date; without a date it counts as running.
    # Unknown pay of a licensed plant stays None: under fixed pay standing at a low price loses
    # income, so no stop may rest on a guess.
    row = in_force(rows, day)
    if row is None or row.licence_kind != LicenceKind.LICENSED:
        return False
    if row.scheme in FIXED_PRICE_SCHEMES:
        return row.scheme_ends_on is not None and day > row.scheme_ends_on
    return True if row.scheme == SchemeKind.MARKET else None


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


def regime_warnings(row: RegimeRow) -> list[RegimeWarning]:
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
    return warnings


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
        "connection_power_mw",
        "seller_other",
        "scheme",
        "scheme_ends_on",
        "support_price",
        "purchase_start",
        "feeds_consumer_at_connection_point",
    ):
        if getattr(row, attr) is not None:
            sources[attr] = ValueSource.DECLARED
    if row.grid_level is not None:
        sources["grid_level"] = grid_level_source or ValueSource.DECLARED
    return sources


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


def _starts_with_support(row: RegimeRow) -> bool:
    return row.scheme in FIXED_PRICE_SCHEMES and (
        row.scheme_ends_on is None or row.first_day <= row.scheme_ends_on
    )


@dataclass(frozen=True)
class FieldScope:
    applies: Callable[[RegimeRow], bool]
    refusal: StrPromise


FIELD_SCOPES: Mapping[str, FieldScope] = {
    "licence_power_mwe": FieldScope(
        lambda row: row.licence_kind == LicenceKind.LICENSED, LICENSED_ONLY_FIELD
    ),
    "purchase_start": FieldScope(
        lambda row: row.licence_kind == LicenceKind.UNLICENSED, UNLICENSED_ONLY_FIELD
    ),
    "feeds_consumer_at_connection_point": FieldScope(
        lambda row: row.licence_kind == LicenceKind.UNLICENSED, UNLICENSED_ONLY_FIELD
    ),
    "seller_other": FieldScope(lambda row: row.seller == SellerKind.OTHER, OTHER_SELLER_ONLY_FIELD),
    "scheme_ends_on": FieldScope(
        lambda row: row.scheme in ENDING_SCHEMES, ENDING_SCHEME_ONLY_FIELD
    ),
    # After `scheme_ends_on`, on which these two depend.
    "support_price": FieldScope(_starts_with_support, SUPPORT_PRICE_ONLY_FIELD),
    "support_price_unit": FieldScope(_starts_with_support, SUPPORT_PRICE_ONLY_FIELD),
}


def _allowed_schemes(row: RegimeRow) -> frozenset[SchemeKind]:
    return LICENSED_SCHEMES if row.licence_kind == LicenceKind.LICENSED else UNLICENSED_SCHEMES


def _inherits_grid_level(row: RegimeRow, base: RegimeRow) -> bool:
    return row.licence_kind == LicenceKind.LICENSED and (
        base.licence_kind == LicenceKind.LICENSED
        or base.field_sources.get("grid_level") == ValueSource.DECLARED
    )


def _inherits_assumed_seller(
    row: RegimeRow, base: RegimeRow | None, provided: frozenset[str] | None
) -> bool:
    return (
        provided is not None
        and "seller" not in provided
        and base is not None
        and base.licence_kind == row.licence_kind
        and base.field_sources.get("seller") == ValueSource.ASSUMED
    )


def _merge_omitted_fields(
    row: RegimeRow,
    base: RegimeRow | None,
    provided: frozenset[str] | None,
) -> RegimeRow:
    if provided is None or base is None:
        return row
    inherited: dict[str, Any] = {
        "connection_power_mw": base.connection_power_mw,
        "scheme": base.scheme if base.scheme in _allowed_schemes(row) else None,
        "grid_level": base.grid_level if _inherits_grid_level(row, base) else None,
    }
    if _inherits_assumed_seller(row, base, provided):
        inherited["seller"] = base.seller
    merged = replace(
        row, **{name: value for name, value in inherited.items() if name not in provided}
    )
    if merged.scheme != base.scheme:
        base = replace(base, scheme_ends_on=None, support_price=None, support_price_unit=None)
    if provided & SUPPORT_PRICE_FIELDS:
        # An amount never takes over the unit of the one before, nor a unit its amount.
        provided |= SUPPORT_PRICE_FIELDS
    for name, scope in FIELD_SCOPES.items():
        if name not in provided:
            omitted: dict[str, Any] = {name: getattr(base, name) if scope.applies(merged) else None}
            merged = replace(merged, **omitted)
    return merged


def _check_workspace_seller_other(row: RegimeRow) -> None:
    if row.seller == SellerKind.OTHER and not row.seller_other:
        raise DomainError(ErrorCode.INVALID_REQUEST, SELLER_OTHER_REQUIRED, field="seller_other")


def _resolve_workspace_row(
    row: RegimeRow,
    latest: Sequence[RegimeRow],
    *,
    entry: int,
    current: RegimeRow | None = None,
    seller_source: str = ValueSource.DECLARED,
) -> RegimeRow:
    if not row.seller:
        raise DomainError(ErrorCode.INVALID_REQUEST, SELLER_REQUIRED, field="seller")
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
    candidate = replace(row, entry=entry, grid_level=grid_level)
    return replace(
        candidate,
        field_sources=build_row_sources(
            candidate, grid_level_source=grid_source, seller_source=seller_source
        ),
    )


def _check_positive_float(value: float | None, field_name: str) -> None:
    if value is not None and (isinstance(value, bool) or not isfinite(value) or value <= 0):
        raise DomainError(ErrorCode.INVALID_REQUEST, POSITIVE_NUMBER, field=field_name)


def _check_nonnegative_float(value: float | None, field_name: str) -> None:
    if value is not None and (isinstance(value, bool) or not isfinite(value) or value < 0):
        raise DomainError(ErrorCode.INVALID_REQUEST, NONNEGATIVE_NUMBER, field=field_name)


def _check_support_price(price: Decimal | None, unit: str | None) -> None:
    if price is None and unit is None:
        return
    if price is None:
        raise DomainError(ErrorCode.INVALID_REQUEST, ENTER_A_VALUE, field="support_price")
    if unit is None:
        raise DomainError(
            ErrorCode.INVALID_REQUEST, SUPPORT_PRICE_UNIT_REQUIRED, field="support_price_unit"
        )
    low, high = SUPPORT_PRICE_RANGES[unit]
    if not low <= price <= high:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            gettext("Enter a price between %(low)s and %(high)s %(unit)s.")
            % {
                "low": low,
                "high": number_format(high, force_grouping=True),
                "unit": SupportPriceUnit(unit).label,
            },
            field="support_price",
        )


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
    if initial.scheme is not None:
        licensed = initial.licence_kind == LicenceKind.LICENSED
        allowed = LICENSED_SCHEMES if licensed else UNLICENSED_SCHEMES
        if initial.scheme not in allowed:
            raise DomainError(
                ErrorCode.INVALID_REQUEST,
                LICENSED_SCHEME_ERROR if licensed else UNLICENSED_SCHEME_ERROR,
                field="scheme",
            )
    if initial.scheme_ends_on is not None and initial.scheme not in ENDING_SCHEMES:
        raise DomainError(
            ErrorCode.INVALID_REQUEST, ENDING_SCHEME_ONLY_FIELD, field="scheme_ends_on"
        )


def _check_single_row(row: RegimeRow) -> None:
    if row.licence_kind not in LicenceKind.values:
        raise DomainError(ErrorCode.INVALID_REQUEST, field="licence_kind")
    licensed = row.licence_kind == LicenceKind.LICENSED
    if row.seller not in (LICENSED_SELLERS if licensed else UNLICENSED_SELLERS):
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            LICENSED_SELLER_ERROR if licensed else UNLICENSED_SELLER_ERROR,
            field="seller",
        )
    if row.scheme is not None and row.scheme not in _allowed_schemes(row):
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            LICENSED_SCHEME_ERROR if licensed else UNLICENSED_SCHEME_ERROR,
            field="scheme",
        )
    for name, scope in FIELD_SCOPES.items():
        if getattr(row, name) is not None and not scope.applies(row):
            raise DomainError(ErrorCode.INVALID_REQUEST, scope.refusal, field=name)
    if row.purchase_start is not None and row.purchase_start.year > MAX_PURCHASE_START_YEAR:
        raise DomainError(
            ErrorCode.INVALID_REQUEST, PURCHASE_START_TOO_LATE, field="purchase_start"
        )
    _check_positive_float(row.licence_power_mwe, "licence_power_mwe")
    _check_nonnegative_float(row.connection_power_mw, "connection_power_mw")
    _check_support_price(row.support_price, row.support_price_unit)
    if row.grid_level is not None and row.grid_level not in GridLevel.values:
        raise DomainError(ErrorCode.INVALID_REQUEST, field="grid_level")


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
    rows = (
        PlantRegimeRow.objects.filter(regime_id=regime_id)
        .order_by("first_day")
        .values(
            item=JSONObject(
                entry=F("entry"),
                first_day=F("first_day"),
                licence_kind=F("licence_kind"),
                licence_power_mwe=F("licence_power_mwe"),
                connection_power_mw=F("connection_power_mw"),
                seller=F("seller"),
                seller_other=F("seller_other"),
                scheme=F("scheme"),
                scheme_ends_on=F("scheme_ends_on"),
                # As text, since a JSON number would come back as a float.
                support_price=Cast("support_price", models.TextField()),
                support_price_unit=F("support_price_unit"),
                purchase_start=F("purchase_start"),
                grid_level=F("grid_level"),
                feeds_consumer_at_connection_point=F("feeds_consumer_at_connection_point"),
                field_sources=F("field_sources"),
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
    return plants.annotate(regime_version=Subquery(revision))


def _opt_date(value: str | None) -> date | None:
    return date.fromisoformat(value) if value is not None else None


def decode_regime_rows(rows: Sequence[RegimeRowJSON]) -> tuple[RegimeRow, ...]:
    return tuple(
        RegimeRow(
            entry=row["entry"],
            first_day=date.fromisoformat(row["first_day"]),
            licence_kind=row["licence_kind"],
            licence_power_mwe=row["licence_power_mwe"],
            connection_power_mw=row["connection_power_mw"],
            seller=row["seller"],
            seller_other=row["seller_other"],
            scheme=row["scheme"],
            scheme_ends_on=_opt_date(row["scheme_ends_on"]),
            support_price=Decimal(price) if (price := row["support_price"]) is not None else None,
            support_price_unit=row["support_price_unit"],
            purchase_start=_opt_date(row["purchase_start"]),
            grid_level=row["grid_level"],
            feeds_consumer_at_connection_point=row["feeds_consumer_at_connection_point"],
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
            connection_power_mw=row.connection_power_mw,
            seller=row.seller,
            seller_other=row.seller_other,
            scheme=row.scheme,
            scheme_ends_on=row.scheme_ends_on,
            support_price=row.support_price,
            support_price_unit=row.support_price_unit,
            purchase_start=row.purchase_start,
            grid_level=row.grid_level,
            feeds_consumer_at_connection_point=row.feeds_consumer_at_connection_point,
            field_sources=row.field_sources,
        )
        for row in regime.rows.all()
    )


def latest_regime(plant_id: int) -> PlantRegime | None:
    return (
        PlantRegime.objects.filter(plant_id=plant_id)
        .order_by("-revision")
        .prefetch_related("rows")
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


def market_pays(plant: Plant, day: date) -> bool | None:
    """`paid_market_price` by the latest record; None also without one."""
    regime = plant_regime(plant)
    return None if regime is None else paid_market_price(regime[1], day)


def regime_details(row: RegimeRow) -> dict[str, object]:
    return {
        "first_day": row.first_day.isoformat(),
        "licence_kind": row.licence_kind,
        "licence_power_mwe": without_negative_zero(row.licence_power_mwe),
        "connection_power_mw": without_negative_zero(row.connection_power_mw),
        "seller": row.seller,
        "seller_other": row.seller_other,
        "scheme": row.scheme,
        "scheme_ends_on": row.scheme_ends_on.isoformat() if row.scheme_ends_on else None,
        "support_price": row.support_price,
        "support_price_unit": row.support_price_unit,
        "purchase_start": row.purchase_start.isoformat() if row.purchase_start else None,
        "grid_level": row.grid_level,
        "feeds_consumer_at_connection_point": row.feeds_consumer_at_connection_point,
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
        PlantRegimeRow.objects.bulk_create(
            PlantRegimeRow(
                regime=regime,
                plant=plant,
                entry=row.entry,
                first_day=row.first_day,
                licence_kind=row.licence_kind,
                licence_power_mwe=row.licence_power_mwe,
                connection_power_mw=row.connection_power_mw,
                seller=row.seller,
                seller_other=row.seller_other,
                scheme=row.scheme,
                scheme_ends_on=row.scheme_ends_on,
                support_price=row.support_price,
                support_price_unit=row.support_price_unit,
                purchase_start=row.purchase_start,
                grid_level=row.grid_level,
                feeds_consumer_at_connection_point=row.feeds_consumer_at_connection_point,
                field_sources=dict(row.field_sources),
            )
            for row in rows
        )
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
        scheme=initial.scheme,
        scheme_ends_on=initial.scheme_ends_on,
        grid_level=grid_level,
        feeds_consumer_at_connection_point=initial.feeds_consumer_at_connection_point,
        connection_power_mw=initial.connection_power_mw,
    )
    row = replace(
        row,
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


def save_regime(  # noqa: C901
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
                .prefetch_related("rows")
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
                keep_assumed = _inherits_assumed_seller(
                    operation.row, base_in_force, operation.provided
                )
                merged = _merge_omitted_fields(
                    operation.row,
                    base_in_force,
                    operation.provided,
                )
                resolved = _resolve_workspace_row(
                    merged,
                    latest_rows,
                    entry=next_entry,
                    seller_source=ValueSource.ASSUMED if keep_assumed else ValueSource.DECLARED,
                )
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
                keep_assumed = _inherits_assumed_seller(operation.row, original, operation.provided)
                merged = _merge_omitted_fields(operation.row, original, operation.provided)
                resolved = _resolve_workspace_row(
                    merged,
                    latest_rows,
                    entry=entry,
                    current=current,
                    seller_source=ValueSource.ASSUMED if keep_assumed else ValueSource.DECLARED,
                )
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
                .prefetch_related("rows")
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


def enter_support_price(
    access: Platform,
    plant_id: int,
    *,
    expected_revision: int,
    first_day: date,
    price: Decimal,
    unit: str,
    reference: str,
) -> bool:
    """The price an operator read in a document, from `first_day` on, kept with that document."""
    require_platform_admin(access.user)
    plant = Plant.objects.select_related("region").get(pk=plant_id)
    shown = PlantRegime.objects.filter(plant=plant, revision=expected_revision).first()
    row = in_force(regime_rows(shown), first_day) if shown else None
    if row is None or not _starts_with_support(replace(row, first_day=first_day)):
        raise DomainError(ErrorCode.INVALID_REQUEST, NO_SUPPORT_ON_DAY, field="first_day")
    priced = replace(row, first_day=first_day, support_price=price, support_price_unit=unit)
    change = CorrectRegime if first_day == row.first_day else AddRegime
    with transaction.atomic():
        before = PlantRegime.objects.filter(plant=plant).aggregate(last=Max("revision"))["last"]
        save_regime(
            access,
            plant.region.tenant_id,
            plant.region_id,
            plant.pk,
            expected_revision,
            change(priced, SUPPORT_PRICE_FIELDS),
        )
        after = PlantRegime.objects.filter(plant=plant).aggregate(last=Max("revision"))["last"]
        source = (
            PlantRegimeEvidence.objects.filter(plant=plant, kind=RegimeEvidenceKind.SUPPORT_PRICE)
            .order_by("-pk")
            .first()
        )
        if after == before and source is not None and source.reference == reference:
            return False
        record_regime_evidence(
            access.user, plant.pk, kind=RegimeEvidenceKind.SUPPORT_PRICE, reference=reference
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
