from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.db.models import DecimalField, Value
from django.db.models.functions import Cast
from django.test import Client
from django.urls import reverse
from psycopg.errors import CheckViolation

from pyracast.accounts.authorization import Platform
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.errors import DomainError
from pyracast.plants.approval import regime_evidence_missing
from pyracast.plants.models import (
    Plant,
    PlantEvent,
    PlantRegime,
    PlantRegimeEvidence,
    PlantRegimeRow,
)
from pyracast.plants.regime import (
    RegimeRow,
    enter_support_price,
    latest_regime,
    plant_regime,
    with_latest_regime,
)
from tests.support.api import verified_admin
from tests.support.domain import System, make_system, plant_today
from tests.support.support_visits import operator_in_visit, support_headers

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

DOLLARS: dict[str, Any] = {"support_price": 13.3, "support_price_unit": "us_cent_kwh"}


class Settings:
    """The pay settings of one licensed plant, as a member of its workspace saves them."""

    def __init__(self, system: System, tenant: Tenant | None = None, **first: Any) -> None:
        self.client = Client(headers={"Accept-Language": "en"})
        tenant = tenant or system.tenant
        self.client.force_login(Membership.objects.filter(tenant=tenant).earliest("pk").user)
        self.first_day = plant_today() - timedelta(days=30)
        created = self.client.post(
            f"/api/tenants/{tenant.pk}/sites/",
            {
                "name": "Solar Park",
                "latitude": 39.1,
                "longitude": 32.1,
                "mount_card": "ground_fixed",
                "direction": "south",
                "dc_capacity_mw": 12.0,
                "permitted_power_mw": 10.0,
                "production_start": self.first_day.isoformat(),
                "site_equipment": "none",
                "licence_choice": "licensed",
                "seller": "self",
                "scheme": "yekdem",
                **first,
            },
            content_type="application/json",
        )
        assert created.status_code == 201, created.content
        site = created.json()
        self.plant_id = site["plant"]["id"]
        self.url = f"/api/tenants/{tenant.pk}/regions/{site['id']}/plants/{self.plant_id}/regime/"

    @property
    def revision(self) -> int:
        regime = latest_regime(self.plant_id)
        assert regime is not None
        return regime.revision

    @property
    def rows(self) -> tuple[RegimeRow, ...]:
        loaded = plant_regime(Plant.objects.get(pk=self.plant_id))
        assert loaded is not None
        return loaded[1]

    def save(self, operation: str = "correct", *, language: str = "en", **values: Any) -> Any:
        body = {
            "operation": operation,
            "revision": self.revision,
            "first_day": self.first_day.isoformat(),
            "licence_kind": "licensed",
            "seller": "self",
            **({"entry": 1} if operation == "correct" else {}),
            **values,
        }
        return self.client.post(
            self.url,
            body,
            content_type="application/json",
            headers={"Accept-Language": language},
        )

    def saved(self, operation: str = "correct", **values: Any) -> dict[str, Any]:
        response = self.save(operation, **values)
        assert response.status_code == 200, response.content
        (row,) = (
            row
            for row in response.json()["regime"]["rows"]
            if row["first_day"] == values.get("first_day", self.first_day.isoformat())
        )
        return dict(row)

    def refused(self, **values: Any) -> dict[str, str]:
        response = self.save(**values)
        assert response.status_code == 400, response.content
        return dict(response.json()["fields"])


def price(row: dict[str, Any]) -> tuple[Any, Any, Any]:
    return (
        row["support_price"],
        row["support_price_unit"],
        row["field_sources"].get("support_price"),
    )


NOT_KNOWN = (None, None, None)


@pytest.mark.parametrize("operation", ["add", "correct"])
@pytest.mark.parametrize(
    "change",
    [
        {"scheme": "yeka"},
        {"scheme": "market"},
        {"scheme": "other"},
        {"scheme": None},
        {"licence_kind": "unlicensed", "seller": "incumbent_supplier"},
    ],
    ids=["yeka", "market", "other", "not known", "unlicensed"],
)
def test_a_change_of_scheme_never_keeps_the_price_of_the_one_before(
    operation: str, change: dict[str, Any]
) -> None:
    settings = Settings(make_system())
    assert price(settings.saved(**DOLLARS)) == (13.3, "us_cent_kwh", "declared")

    later = (settings.first_day + timedelta(days=10)).isoformat()
    day = {"first_day": later} if operation == "add" else {}
    assert price(settings.saved(operation, **day, **change)) == NOT_KNOWN


def test_an_edit_of_another_field_keeps_the_price_and_null_takes_it_away() -> None:
    settings = Settings(make_system())
    settings.saved(**DOLLARS)

    kept = settings.saved(seller="aggregator", scheme_ends_on="2026-12-31")
    assert price(kept) == (13.3, "us_cent_kwh", "declared")
    later = (settings.first_day + timedelta(days=5)).isoformat()
    added = settings.saved("add", first_day=later, seller="self")
    assert price(added) == (13.3, "us_cent_kwh", "declared")

    cleared = settings.saved(seller="aggregator", support_price=None, scheme_ends_on="2026-12-31")
    assert price(cleared) == NOT_KNOWN


def test_a_price_is_read_back_as_the_decimal_that_was_entered() -> None:
    settings = Settings(make_system())
    settings.saved(support_price="6.990001", support_price_unit="us_cent_kwh")

    (stored,) = settings.rows
    (joined,) = plant_regime(with_latest_regime(Plant.objects.all()).get(pk=settings.plant_id))[1]  # type: ignore[index]
    assert stored.support_price == joined.support_price == Decimal("6.990001")
    assert type(joined.support_price) is Decimal
    assert stored == joined


def test_rows_that_differ_only_in_price_are_two_rows() -> None:
    settings = Settings(make_system(), scheme="yeka")
    settings.saved(support_price=1100, support_price_unit="tl_mwh")
    quarter = (settings.first_day + timedelta(days=10)).isoformat()
    settings.saved("add", first_day=quarter, support_price=1180.5, support_price_unit="tl_mwh")

    assert [row.support_price for row in settings.rows] == [1100, Decimal("1180.5")]
    same = settings.save(
        "add",
        first_day=(settings.first_day + timedelta(days=20)).isoformat(),
        support_price=1180.5,
        support_price_unit="tl_mwh",
    )
    assert same.status_code == 400


@pytest.mark.parametrize(
    ("values", "field", "english", "turkish"),
    [
        (
            {"support_price": 13.3},
            "support_price_unit",
            "Choose the unit of the price.",
            "Fiyat\u0131n birimini seçin.",
        ),
        (
            {"support_price": None, "support_price_unit": "tl_mwh"},
            "support_price",
            "Enter a value.",
            "Bir değer girin.",
        ),
        (
            {"support_price": 13.3, "support_price_unit": "tl_mwh"},
            "support_price",
            "Enter a price between 100 and 50,000 TL/MWh.",
            "100 ile 50.000 TL/MWh aras\u0131nda bir fiyat girin.",
        ),
        (
            {"support_price": 6650, "support_price_unit": "us_cent_kwh"},
            "support_price",
            "Enter a price between 1 and 50 US cents/kWh.",
            "1 ile 50 ABD cent/kWh aras\u0131nda bir fiyat girin.",
        ),
        (
            {"scheme": "market", **DOLLARS},
            "support_price",
            "This field applies only while YEKDEM or YEKA support runs.",
            "Bu alan yaln\u0131zca YEKDEM veya YEKA desteği sürerken geçerlidir.",
        ),
    ],
    ids=["no unit", "no amount", "cents as lira", "lira as cents", "market"],
)
def test_a_price_that_cannot_be_right_is_refused_in_both_languages(
    values: dict[str, Any], field: str, english: str, turkish: str
) -> None:
    settings = Settings(make_system())
    # The unit of an earlier price never completes a new amount.
    settings.saved(**DOLLARS)

    assert settings.refused(**values) == {field: english}
    assert settings.refused(**values, language="tr") == {field: turkish}
    assert settings.revision == 2


def test_no_price_begins_after_support_has_ended() -> None:
    settings = Settings(make_system())
    last_day = settings.first_day + timedelta(days=10)
    settings.saved(**DOLLARS, scheme_ends_on=last_day.isoformat())
    after = {"first_day": (last_day + timedelta(days=1)).isoformat()}

    for operation in ("add", "correct"):
        refused = settings.refused(operation=operation, **after, **DOLLARS)
        assert refused == {
            "support_price": "This field applies only while YEKDEM or YEKA support runs."
        }
    console = Console(settings.plant_id)
    answer = console.enter(expected_revision=settings.revision, **after)
    assert answer.status_code == 400
    assert "no YEKDEM or YEKA support recorded on this day" in answer.content.decode()
    assert not PlantRegimeEvidence.objects.exists()

    # Another change after the end leaves the price with the days that were supported.
    assert price(settings.saved("add", **after, seller="aggregator")) == NOT_KNOWN
    first, later = settings.rows
    assert (first.support_price, later.support_price) == (Decimal("13.3"), None)
    assert "Support price" in console.page()
    # Its last day is a day with support.
    day = {"first_day": last_day.isoformat()}
    kept = settings.saved("add", **day, support_price=14, support_price_unit="us_cent_kwh")
    assert price(kept) == (14, "us_cent_kwh", "declared")


def test_an_edit_on_an_older_revision_conflicts() -> None:
    settings = Settings(make_system())
    settings.saved(**DOLLARS)

    stale = settings.save(revision=1, support_price=14, support_price_unit="us_cent_kwh")
    assert stale.status_code == 409
    assert [row.support_price for row in settings.rows] == [Decimal("13.3")]


def test_two_workspaces_keep_their_own_price_and_a_visit_only_reads_it() -> None:
    system = make_system()
    other = Tenant.objects.create(name="Other workspace")
    owner = User.objects.create_user(username="other-owner")
    Membership.objects.create(tenant=other, user=owner, role=WorkspaceRole.ADMIN)
    viewer = User.objects.create_user(username="viewer")
    Membership.objects.create(tenant=system.tenant, user=viewer, role=WorkspaceRole.VIEWER)
    ours = Settings(system)
    theirs = Settings(system, other)
    ours.saved(**DOLLARS)
    theirs.saved(support_price=14.1, support_price_unit="us_cent_kwh")
    assert [row.support_price for row in ours.rows] == [Decimal("13.3")]
    assert [row.support_price for row in theirs.rows] == [Decimal("14.1")]

    def shown(client: Client, **headers: str) -> Any:
        answer = client.get(f"/api/tenants/{system.tenant.pk}/sites/", headers=headers)
        assert answer.status_code == 200, answer.content
        (site,) = (
            site
            for site in answer.json()["results"]
            if (site["plant"] or {}).get("id") == ours.plant_id
        )
        return site["plant"]["regime"]["rows"][0]["support_price"]

    reader = Client()
    reader.force_login(viewer)
    assert shown(reader) == 13.3
    assert theirs.client.get(f"/api/tenants/{system.tenant.pk}/sites/").status_code == 403

    operator, visit = operator_in_visit(system.tenant)
    headers = support_headers(operator, visit)
    assert shown(operator, **headers) == 13.3
    ours.client = operator
    body = {"operation": "correct", "revision": 2, "entry": 1, "licence_kind": "licensed"}
    written = operator.post(
        ours.url,
        {**body, "seller": "self", "first_day": ours.first_day.isoformat(), **DOLLARS},
        content_type="application/json",
        headers=headers,
    )
    assert (written.status_code, written.json()["code"]) == (403, "support_read_only")


def test_postgresql_refuses_half_a_price_and_one_without_support() -> None:
    settings = Settings(make_system())
    regime = PlantRegime.objects.get(plant_id=settings.plant_id)
    (row,) = regime.rows.all()
    whole = {
        "support_price": Decimal("13.3"),
        "support_price_unit": "us_cent_kwh",
        "field_sources": {**row.field_sources, "support_price": "declared"},
    }
    unlicensed = {"licence_kind": "unlicensed", "seller": "incumbent_supplier"}
    breaches: list[dict[str, Any]] = [
        {"support_price": None},
        {"support_price_unit": None},
        {"field_sources": row.field_sources},
        {"support_price": None, "support_price_unit": None},
        {"support_price": Decimal(0)},
        {"support_price": Decimal(-1)},
        {"support_price": Cast(Value("NaN"), DecimalField(max_digits=12, decimal_places=6))},
        {"support_price_unit": "eur_cent_kwh"},
        {"scheme": None},
        {"scheme": "market"},
        {"scheme": "other"},
        {"scheme": "unlicensed_purchase", **unlicensed},
        {"scheme": None, **unlicensed},
    ]

    def store(day: int, **values: Any) -> None:
        PlantRegimeRow.objects.create(
            regime=regime,
            plant=regime.plant,
            entry=10 + day,
            first_day=settings.first_day + timedelta(days=day),
            **{"licence_kind": "licensed", "seller": "self", "scheme": "yekdem", **values},
        )

    for day, breach in enumerate(breaches, start=1):
        with pytest.raises(IntegrityError) as raised, transaction.atomic():
            store(day, **{**whole, **breach})
        assert isinstance(raised.value.__cause__, CheckViolation), breach
    store(20, **whole)
    store(21, scheme="yeka", field_sources=row.field_sources)


class Console:
    def __init__(self, plant_id: int) -> None:
        self.client, self.operator = verified_admin()
        self.plant = Plant.objects.select_related("region").get(pk=plant_id)
        self.url = reverse("admin:workspace_plant", args=(self.plant.region_id,))

    def page(self, language: str = "en") -> str:
        answer = self.client.get(self.url, headers={"Accept-Language": language})
        assert answer.status_code == 200
        return answer.content.decode()

    def enter(self, **values: Any) -> Any:
        fields = {
            "expected_revision": 1,
            "support_price": "13.3",
            "support_price_unit": "us_cent_kwh",
            "reference": "Contract 7",
            **values,
        }
        body = {f"support-{name}": str(value) for name, value in fields.items()}
        return self.client.post(self.url, {"action": "enter_support_price", **body})


def test_an_operator_enters_a_price_with_its_source() -> None:
    settings = Settings(make_system())
    console = Console(settings.plant_id)
    assert "Not entered" in console.page()
    first = settings.first_day.isoformat()

    assert console.enter(first_day=first).status_code == 302
    assert price(settings.saved()) == (13.3, "us_cent_kwh", "declared")
    (source,) = PlantRegimeEvidence.objects.all()
    assert (source.kind, source.reference) == ("support_price", "Contract 7")
    assert source.checked_by == console.operator
    # Where a price was read is no proof of the licence.
    assert regime_evidence_missing([settings.plant_id], verified_market_code=False)
    assert "13.3 US cents/kWh" in console.page()
    assert "13,3 ABD cent/kWh" in console.page("tr")

    # The same press again stores nothing, and another source of the same price is kept.
    events = PlantEvent.objects.count()
    assert console.enter(first_day=first).status_code == 302
    assert (settings.revision, PlantEvent.objects.count()) == (2, events)
    console.enter(first_day=first, reference="Invoice 3")
    assert settings.revision == 2
    assert PlantRegimeEvidence.objects.count() == 2

    later = (settings.first_day + timedelta(days=7)).isoformat()
    console.enter(
        expected_revision=2, first_day=later, support_price="7000.5", support_price_unit="tl_mwh"
    )
    assert [(row.support_price, row.support_price_unit) for row in settings.rows] == [
        (Decimal("13.3"), "us_cent_kwh"),
        (Decimal("7000.5"), "tl_mwh"),
    ]
    assert "7,000.5 TL/MWh" in console.page()
    for event in PlantEvent.objects.values_list("details", flat=True):
        assert "7000" not in str(event)


def test_the_console_refuses_a_price_it_cannot_place() -> None:
    settings = Settings(make_system())
    console = Console(settings.plant_id)
    first = settings.first_day

    for values, message in (
        ({"first_day": first - timedelta(days=1)}, "no YEKDEM or YEKA support recorded"),
        ({"first_day": first, "expected_revision": 9}, "no YEKDEM or YEKA support recorded"),
        ({"first_day": first, "support_price": "6650"}, "between 1 and 50"),
        ({"first_day": first, "reference": " "}, "This field is required."),
    ):
        refused = console.enter(**values)
        assert refused.status_code == 400
        assert message in refused.content.decode()
    assert settings.revision == 1
    assert not PlantRegimeEvidence.objects.exists()

    settings.saved(scheme="market")
    assert "Enter support price" not in console.page()
    with pytest.raises(DomainError):
        enter_support_price(
            Platform(console.operator),
            settings.plant_id,
            expected_revision=2,
            first_day=first,
            price=Decimal("13.3"),
            unit="us_cent_kwh",
            reference="Contract 7",
        )
    empty = make_system(label="empty")
    missing = console.client.post(
        reverse("admin:workspace_plant", args=(empty.region.pk,)),
        {"action": "enter_support_price"},
    )
    assert missing.status_code == 400


def test_the_price_of_the_law_is_offered_and_stored_only_by_a_press() -> None:
    offered = "Save 13.3 US cents/kWh"
    late = Settings(make_system())
    assert offered not in Console(late.plant_id).page()
    assert price(late.saved()) == NOT_KNOWN

    settings = Settings(
        make_system(label="early"), name="Early Park", latitude=38.0, production_start="2018-05-01"
    )
    console = Console(settings.plant_id)
    assert offered in console.page()
    assert settings.rows[0].support_price is None

    first = settings.rows[0].first_day.isoformat()
    console.enter(first_day=first, reference="Law 5346, Schedule I")
    assert settings.rows[0].support_price == Decimal("13.3")
    assert offered not in console.page()
