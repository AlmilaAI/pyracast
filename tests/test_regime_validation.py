from datetime import date, timedelta
from typing import Any

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError
from django.test import Client
from django.urls import reverse

from pyracast.accounts.authorization import Member
from pyracast.errors import DomainError, ErrorCode
from pyracast.plants.models import (
    GridLevel,
    LicenceKind,
    Plant,
    PlantSubmission,
    RegimeEvidenceKind,
    SchemeKind,
    SellerKind,
)
from pyracast.plants.regime import (
    AddRegime,
    DeleteRegime,
    InitialRegime,
    RegimeConflictError,
    RegimeRow,
    check_initial_regime,
    check_regime_rows,
    correct_unlicensed_grid_level,
    record_regime_evidence,
    save_regime,
    ten_years_after,
)
from tests.support.admin_setup import submitted_plant
from tests.support.api import verified_admin
from tests.support.domain import make_system, plant_today

pytestmark = pytest.mark.django_db(transaction=True)


def _row(**overrides: Any) -> RegimeRow:
    base: dict[str, Any] = {
        "entry": 1,
        "first_day": date(2025, 1, 1),
        "licence_kind": LicenceKind.LICENSED,
        "seller": SellerKind.SELF,
    }
    base.update(overrides)
    return RegimeRow(**base)


def test_ten_years_after_handles_leap_day() -> None:
    assert ten_years_after(date(2024, 2, 29)) == date(2034, 2, 28)
    assert ten_years_after(date(2025, 3, 15)) == date(2035, 3, 15)


def test_initial_regime_validation_rejects_unknown_licence_kind() -> None:
    with pytest.raises(DomainError) as exc:
        check_initial_regime(InitialRegime(licence_kind="unknown", seller=SellerKind.SELF))
    assert exc.value.field == "licence_kind"


@pytest.mark.parametrize(
    ("row", "expected_field"),
    [
        (_row(licence_kind="unknown"), "licence_kind"),
        (
            _row(
                licence_kind=LicenceKind.UNLICENSED,
                seller=SellerKind.INCUMBENT_SUPPLIER,
                licence_power_mwe=5.0,
            ),
            "licence_power_mwe",
        ),
        (_row(licence_power_mwe=0.0), "licence_power_mwe"),
        (_row(connection_power_mw=-1.0), "connection_power_mw"),
        (_row(seller_other="Broker"), "seller_other"),
        (_row(purchase_start=date(2024, 6, 1)), "purchase_start"),
        (_row(feeds_consumer_at_connection_point=False), "feeds_consumer_at_connection_point"),
        (_row(scheme_ends_on=date(2034, 12, 31)), "scheme_ends_on"),
        (_row(scheme=SchemeKind.MARKET, scheme_ends_on=date(2034, 12, 31)), "scheme_ends_on"),
        (_row(grid_level="unknown"), "grid_level"),
    ],
)
def test_regime_row_validation_rejects_inconsistent_fields(
    row: RegimeRow, expected_field: str
) -> None:
    with pytest.raises(DomainError) as exc:
        check_regime_rows([row], date(2026, 1, 1))
    assert exc.value.field == expected_field


def test_check_regime_rows_rejects_future_only_duplicate_day_and_adjacent_equal() -> None:
    today = date(2026, 1, 1)
    with pytest.raises(DomainError) as exc:
        check_regime_rows([_row(first_day=date(2026, 2, 1))], today)
    assert exc.value.field == "first_day"

    with pytest.raises(DomainError) as dup:
        check_regime_rows(
            [_row(entry=1, first_day=date(2025, 1, 1)), _row(entry=2, first_day=date(2025, 1, 1))],
            today,
            changed_entry=2,
        )
    assert dup.value.field == "first_day"
    assert dup.value.details == {"entry": 1}

    with pytest.raises(DomainError) as eq:
        check_regime_rows(
            [_row(entry=1, first_day=date(2025, 1, 1)), _row(entry=2, first_day=date(2025, 6, 1))],
            today,
            changed_entry=2,
        )
    assert eq.value.field == "seller"


def test_regime_api_validation_conflicts_and_delete_edge_cases() -> None:
    system = make_system()
    plant = submitted_plant(system)
    client = Client()
    client.force_login(system.member)
    url = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/regime/"
    today = plant_today()
    day1 = (today - timedelta(days=30)).isoformat()
    day2 = (today - timedelta(days=10)).isoformat()
    day3 = (today + timedelta(days=10)).isoformat()

    # Serializer validation errors for delete, add, correct.
    r = client.post(
        url,
        {"operation": "delete", "revision": 1, "entry": 1, "seller": "self"},
        content_type="application/json",
    )
    assert r.status_code == 400
    r = client.post(url, {"operation": "delete"}, content_type="application/json")
    assert r.status_code == 400
    assert set(r.json()["fields"]) == {"revision", "entry"}

    r = client.post(url, {"operation": "correct"}, content_type="application/json")
    assert r.status_code == 400
    assert set(r.json()["fields"]) == {"revision", "entry", "first_day", "licence_kind"}
    assert (
        r.json()["fields"]["licence_kind"] == "Choose whether the plant is licensed or unlicensed."
    )

    r_add_en = client.post(url, {"operation": "add"}, content_type="application/json")
    assert r_add_en.status_code == 400
    assert set(r_add_en.json()["fields"]) == {"first_day", "licence_kind", "seller"}
    assert r_add_en.json()["fields"]["seller"] == "Choose who sells the electricity."

    r_tr = client.post(
        url,
        {"operation": "add"},
        content_type="application/json",
        headers={"Accept-Language": "tr"},
    )
    assert r_tr.status_code == 400
    assert (
        r_tr.json()["fields"]["licence_kind"]
        == "Santralin lisansl\u0131 m\u0131 lisanss\u0131z m\u0131 olduğunu seçin."
    )
    assert r_tr.json()["fields"]["seller"] == "Elektriği kimin satt\u0131ğ\u0131n\u0131 seçin."

    # Missing regime with explicit revision -> 409 conflict.
    r = client.post(
        url,
        {
            "operation": "add",
            "revision": 1,
            "first_day": day1,
            "licence_kind": "licensed",
            "seller": "self",
        },
        content_type="application/json",
    )
    assert r.status_code == 409

    # Direct operation call: non-Add with expected_revision=None.
    with pytest.raises(DomainError) as exc:
        save_regime(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            None,
            DeleteRegime(1),
        )
    assert exc.value.field == "revision"

    # First add (revision 1), then another add with revision=None -> conflict.
    ok = client.post(
        url,
        {
            "operation": "add",
            "revision": None,
            "first_day": day1,
            "licence_kind": "licensed",
            "seller": "self",
        },
        content_type="application/json",
    )
    assert ok.status_code == 200
    assert ok.json()["regime"]["revision"] == 1

    dup_null = client.post(
        url,
        {
            "operation": "add",
            "revision": None,
            "first_day": day2,
            "licence_kind": "licensed",
            "seller": "aggregator",
        },
        content_type="application/json",
    )
    assert dup_null.status_code == 409

    # Deleting the sole current row is refused (DELETE_CURRENT).
    sole = client.post(
        url,
        {"operation": "delete", "revision": 1, "entry": 1},
        content_type="application/json",
    )
    assert sole.status_code == 400
    assert "entry" in sole.json()["fields"]

    # Add row 2 (aggregator) and row 3 (self), then delete row 2 -> merges identical neighbours.
    r2 = client.post(
        url,
        {
            "operation": "add",
            "revision": 1,
            "first_day": day2,
            "licence_kind": "licensed",
            "seller": "aggregator",
        },
        content_type="application/json",
    )
    assert r2.status_code == 200
    r3 = client.post(
        url,
        {
            "operation": "add",
            "revision": 2,
            "first_day": day3,
            "licence_kind": "licensed",
            "seller": "self",
        },
        content_type="application/json",
    )
    assert r3.status_code == 200
    assert len(r3.json()["regime"]["rows"]) == 3

    # Correcting a deleted row from an old revision -> conflict; neighbour change -> conflict.
    merged = client.post(
        url,
        {"operation": "delete", "revision": 3, "entry": 2},
        content_type="application/json",
    )
    assert merged.status_code == 200
    assert len(merged.json()["regime"]["rows"]) == 1

    # Stale correct on entry 2 (removed in rev 4) -> 409.
    stale_correct = client.post(
        url,
        {
            "operation": "correct",
            "revision": 3,
            "entry": 2,
            "first_day": day2,
            "licence_kind": "licensed",
            "seller": "other",
            "seller_other": "Industrial buyer",
        },
        content_type="application/json",
    )
    assert stale_correct.status_code == 409

    # Add row 4 at day2, modify row 4 -> stale delete on row 4 from rev 5 -> 409.
    r4 = client.post(
        url,
        {
            "operation": "add",
            "revision": 4,
            "first_day": day2,
            "licence_kind": "licensed",
            "seller": "aggregator",
        },
        content_type="application/json",
    )
    assert r4.status_code == 200
    added_entry = next(
        row["entry"] for row in r4.json()["regime"]["rows"] if row["first_day"] == day2
    )
    r5 = client.post(
        url,
        {
            "operation": "correct",
            "revision": 5,
            "entry": added_entry,
            "first_day": day2,
            "licence_kind": "licensed",
            "seller": "other",
            "seller_other": "Industrial buyer",
        },
        content_type="application/json",
    )
    assert r5.status_code == 200
    stale_del_changed = client.post(
        url,
        {"operation": "delete", "revision": 5, "entry": added_entry},
        content_type="application/json",
    )
    assert stale_del_changed.status_code == 409

    # Neighbour changed -> stale delete on row 1 from rev 4 (before row 4 existed) -> 409.
    stale_del_neighbour = client.post(
        url,
        {"operation": "delete", "revision": 4, "entry": 1},
        content_type="application/json",
    )
    assert stale_del_neighbour.status_code == 409

    # Unknown revision, unknown entry on correct, unknown entry on delete -> 400.
    bad_rev = client.post(
        url,
        {
            "operation": "add",
            "revision": 99,
            "first_day": day3,
            "licence_kind": "licensed",
            "seller": "self",
        },
        content_type="application/json",
    )
    assert bad_rev.status_code == 400
    assert "revision" in bad_rev.json()["fields"]

    bad_correct_entry = client.post(
        url,
        {
            "operation": "correct",
            "revision": 6,
            "entry": 99,
            "first_day": day2,
            "licence_kind": "licensed",
            "seller": "self",
        },
        content_type="application/json",
    )
    assert bad_correct_entry.status_code == 400
    assert "entry" in bad_correct_entry.json()["fields"]

    bad_delete_entry = client.post(
        url,
        {"operation": "delete", "revision": 6, "entry": 99},
        content_type="application/json",
    )
    assert bad_delete_entry.status_code == 400
    assert "entry" in bad_delete_entry.json()["fields"]


def test_regime_update_without_declaration_fails_with_configuration_unavailable() -> None:
    system = make_system()
    plant = Plant.objects.create(region=system.region, name="Bare plant")
    assert not PlantSubmission.objects.filter(plant=plant).exists()
    with pytest.raises(DomainError) as exc:
        save_regime(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            None,
            AddRegime(_row(first_day=plant_today())),
        )
    assert exc.value.code == ErrorCode.CONFIGURATION_UNAVAILABLE


def test_console_regime_actions_and_operations_error_paths() -> None:
    system = make_system(label="console-errors")
    admin_client, operator = verified_admin()
    url = reverse("admin:workspace_plant", args=(system.region.pk,))

    # Region with no plant yet: evidence & grid-level POSTs return 400.
    no_plant_ev = admin_client.post(
        url,
        {
            "action": "record_regime_evidence",
            "regime_evidence-kind": RegimeEvidenceKind.OTHER,
            "regime_evidence-reference": "REF-1",
            "regime_evidence-note": "",
        },
    )
    assert no_plant_ev.status_code == 400
    no_plant_grid = admin_client.post(
        url,
        {
            "action": "correct_unlicensed_grid_level",
            "grid_level-expected_revision": "1",
            "grid_level-entry": "1",
            "grid_level-grid_level": GridLevel.TRANSMISSION,
        },
    )
    assert no_plant_grid.status_code == 400

    plant = submitted_plant(system)
    # Invalid form payloads on console POSTs -> 400.
    bad_ev = admin_client.post(
        url,
        {
            "action": "record_regime_evidence",
            "regime_evidence-kind": "invalid",
            "regime_evidence-reference": "",
        },
    )
    assert bad_ev.status_code == 400
    bad_grid = admin_client.post(
        url,
        {
            "action": "correct_unlicensed_grid_level",
            "grid_level-expected_revision": "",
            "grid_level-entry": "",
            "grid_level-grid_level": "invalid",
        },
    )
    assert bad_grid.status_code == 400

    # Whitespace-only evidence reference raises DomainError inside operation -> console returns 400.
    blank_ref_ev = admin_client.post(
        url,
        {
            "action": "record_regime_evidence",
            "regime_evidence-kind": RegimeEvidenceKind.OTHER,
            "regime_evidence-reference": "   ",
            "regime_evidence-note": "",
        },
    )
    assert blank_ref_ev.status_code == 400

    # Grid-level update when no regime exists -> RegimeConflictError caught -> console returns 400.
    stale_grid = admin_client.post(
        url,
        {
            "action": "correct_unlicensed_grid_level",
            "grid_level-expected_revision": "1",
            "grid_level-entry": "1",
            "grid_level-grid_level": GridLevel.TRANSMISSION,
        },
    )
    assert stale_grid.status_code == 400

    # Direct operation validation errors on evidence and grid-level helpers.
    with pytest.raises(DomainError) as bad_kind:
        record_regime_evidence(operator, plant.pk, kind="unknown", reference="REF-1")
    assert bad_kind.value.field == "kind"

    with pytest.raises(DomainError) as bad_ref:
        record_regime_evidence(operator, plant.pk, kind=RegimeEvidenceKind.OTHER, reference="   ")
    assert bad_ref.value.field == "reference"

    with pytest.raises(DomainError) as bad_gl:
        correct_unlicensed_grid_level(
            operator,
            plant.pk,
            expected_revision=1,
            entry=1,
            grid_level="unknown",
        )
    assert bad_gl.value.field == "grid_level"

    with pytest.raises(RegimeConflictError):
        correct_unlicensed_grid_level(
            operator,
            plant.pk,
            expected_revision=1,
            entry=1,
            grid_level=GridLevel.TRANSMISSION,
        )

    # Declare a licensed row -> missing entry and licensed entry refused.
    save_regime(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        None,
        AddRegime(_row(first_day=plant_today())),
    )
    with pytest.raises(DomainError) as missing_entry:
        correct_unlicensed_grid_level(
            operator,
            plant.pk,
            expected_revision=1,
            entry=99,
            grid_level=GridLevel.TRANSMISSION,
        )
    assert missing_entry.value.field == "entry"

    with pytest.raises(DomainError) as licensed_entry:
        correct_unlicensed_grid_level(
            operator,
            plant.pk,
            expected_revision=1,
            entry=1,
            grid_level=GridLevel.TRANSMISSION,
        )
    assert licensed_entry.value.field == "entry"


def test_management_commands_reject_incompatible_licence_and_seller(
    settings: Any,
) -> None:
    system = make_system()
    with pytest.raises(CommandError):
        call_command(
            "configure_plant",
            username=system.member.username,
            region_id=system.region.pk,
            name="Bad seller",
            mounting_type="fixed",
            production_start=plant_today().isoformat(),
            dc_capacity_mw=10.0,
            export_limit_mw=8.0,
            licence_kind=LicenceKind.LICENSED,
            seller=SellerKind.INCUMBENT_SUPPLIER,
        )

    settings.DEBUG = True
    with pytest.raises(CommandError):
        call_command(
            "fixture_demo",
            username=system.admin.username,
            licence_kind=LicenceKind.UNLICENSED,
            seller=SellerKind.SELF,
        )


def test_a_scheme_end_is_constrained_in_python_and_postgresql() -> None:
    from django.db import transaction
    from psycopg.errors import CheckViolation

    from pyracast.plants.models import PlantRegime, PlantRegimeRow, RegimeOrigin

    for row, field in (
        (_row(scheme=None, scheme_ends_on=date(2034, 12, 31)), "scheme_ends_on"),
        (_row(scheme=SchemeKind.MARKET, scheme_ends_on=date(2034, 12, 31)), "scheme_ends_on"),
        (
            _row(
                licence_kind=LicenceKind.UNLICENSED,
                seller=SellerKind.INCUMBENT_SUPPLIER,
                scheme=SchemeKind.UNLICENSED_PURCHASE,
                scheme_ends_on=date(2034, 12, 31),
            ),
            "scheme_ends_on",
        ),
    ):
        with pytest.raises(DomainError) as exc:
            check_regime_rows([row], date(2026, 1, 1))
        assert exc.value.field == field

    system = make_system()
    plant = submitted_plant(system)
    from tests.support.domain import NOW

    regime = PlantRegime.objects.create(
        plant=plant,
        revision=1,
        recorded_at=NOW,
        actor=system.member,
        origin=RegimeOrigin.WORKSPACE,
    )
    bad_rows: list[dict[str, Any]] = [
        {
            "licence_kind": LicenceKind.LICENSED,
            "seller": SellerKind.SELF,
            "scheme": SchemeKind.MARKET,
            "scheme_ends_on": date(2034, 12, 31),
        },
        {
            "licence_kind": LicenceKind.LICENSED,
            "seller": SellerKind.SELF,
            "scheme": None,
            "scheme_ends_on": date(2034, 12, 31),
        },
        {
            "licence_kind": LicenceKind.UNLICENSED,
            "seller": SellerKind.INCUMBENT_SUPPLIER,
            "scheme": SchemeKind.UNLICENSED_PURCHASE,
            "scheme_ends_on": date(2034, 12, 31),
        },
    ]
    for idx, attrs in enumerate(bad_rows, start=1):
        with pytest.raises(IntegrityError) as raised, transaction.atomic():
            PlantRegimeRow.objects.create(
                regime=regime,
                plant=plant,
                entry=idx,
                first_day=date(2026, 1, idx),
                field_sources={"licence_kind": "declared", "seller": "declared"},
                **attrs,
            )
        assert isinstance(raised.value.__cause__, CheckViolation)


def test_evidence_kinds_match_confirmed_vocabulary() -> None:
    assert list(RegimeEvidenceKind.values) == [
        "epdk_licence",
        "call_letter_or_connection",
        "system_usage_agreement",
        "epias_record",
        "support_price",
        "other",
    ]
    system = make_system(label="evidence-kinds")
    plant = submitted_plant(system)
    _, operator = verified_admin()
    ev1 = record_regime_evidence(
        operator,
        plant.pk,
        kind="system_usage_agreement",
        reference="SUA-1",
    )
    ev2 = record_regime_evidence(
        operator,
        plant.pk,
        kind="epias_record",
        reference="EPIAS-1",
    )
    assert (ev1.kind, ev2.kind) == ("system_usage_agreement", "epias_record")


def test_seller_other_required_in_settings_without_blocking_initial_registration() -> None:
    system = make_system()
    client = Client()
    client.force_login(system.member)
    today = plant_today()
    day1 = (today - timedelta(days=20)).isoformat()
    day2 = (today - timedelta(days=5)).isoformat()

    created = client.post(
        f"/api/tenants/{system.tenant.pk}/sites/",
        {
            "name": "Other seller plant",
            "latitude": 39.2,
            "longitude": 32.8,
            "mount_card": "ground_fixed",
            "direction": "south",
            "production_start": day1,
            "dc_capacity_mw": 10.0,
            "permitted_power_mw": 8.0,
            "licence_choice": "licensed",
            "seller": "other",
            "seller_other": "Bilateral buyer.",
            "site_equipment": "none",
        },
        content_type="application/json",
    )
    assert created.status_code == 201, created.content
    region_id = created.json()["id"]
    plant_id = created.json()["plant"]["id"]
    regime_url = f"/api/tenants/{system.tenant.pk}/regions/{region_id}/plants/{plant_id}/regime/"

    # Correcting the row with seller="other" and blank seller_other is refused.
    refused_correct = client.post(
        regime_url,
        {
            "operation": "correct",
            "revision": 1,
            "entry": 1,
            "first_day": day1,
            "licence_kind": "licensed",
            "seller": "other",
            "seller_other": "   ",
        },
        content_type="application/json",
    )
    assert refused_correct.status_code == 400, refused_correct.content
    assert "seller_other" in refused_correct.json()["fields"]

    # Adding a new row with seller="other" and explicit null seller_other is refused.
    refused_add = client.post(
        regime_url,
        {
            "operation": "add",
            "revision": 1,
            "first_day": day2,
            "licence_kind": "licensed",
            "seller": "other",
            "seller_other": None,
        },
        content_type="application/json",
    )
    assert refused_add.status_code == 400, refused_add.content
    assert "seller_other" in refused_add.json()["fields"]

    # Adding a later dated row with seller="self" is NOT blocked by the untouched initial row.
    added_later = client.post(
        regime_url,
        {
            "operation": "add",
            "revision": 1,
            "first_day": day2,
            "licence_kind": "licensed",
            "seller": "self",
        },
        content_type="application/json",
    )
    assert added_later.status_code == 200, added_later.content

    # Adding a later row switching from seller="self" to seller="other" with omitted
    # seller_other is refused.
    refused_omitted = client.post(
        regime_url,
        {
            "operation": "add",
            "revision": 2,
            "first_day": (today - timedelta(days=2)).isoformat(),
            "licence_kind": "licensed",
            "seller": "other",
        },
        content_type="application/json",
    )
    assert refused_omitted.status_code == 400, refused_omitted.content
    assert "seller_other" in refused_omitted.json()["fields"]

    # First-declaration add via regime API (revision=None) also requires seller_other.
    undeclared_plant = submitted_plant(system)
    refused_initial_add = client.post(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{undeclared_plant.pk}/regime/",
        {
            "operation": "add",
            "revision": None,
            "first_day": day1,
            "licence_kind": "licensed",
            "seller": "other",
        },
        content_type="application/json",
    )
    assert refused_initial_add.status_code == 400, refused_initial_add.content
    assert "seller_other" in refused_initial_add.json()["fields"]

    # InitialRegime rejects feeds_consumer_at_connection_point on a licensed plant.
    with pytest.raises(DomainError) as licensed_feeds:
        check_initial_regime(
            InitialRegime(
                licence_kind=LicenceKind.LICENSED,
                seller=SellerKind.SELF,
                feeds_consumer_at_connection_point=True,
            )
        )
    assert licensed_feeds.value.field == "feeds_consumer_at_connection_point"


def test_unlicensed_purchase_phase_requires_scheme_and_console_formats_date_and_unique_ids() -> (
    None
):
    import re

    from pyracast.plants.regime import unlicensed_purchase_phase

    row_other = _row(
        licence_kind=LicenceKind.UNLICENSED,
        seller=SellerKind.INCUMBENT_SUPPLIER,
        scheme=SchemeKind.OTHER,
        purchase_start=date(2024, 6, 1),
    )
    assert unlicensed_purchase_phase(row_other, date(2026, 1, 1)) is None

    row_none = _row(
        licence_kind=LicenceKind.UNLICENSED,
        seller=SellerKind.INCUMBENT_SUPPLIER,
        scheme=None,
        purchase_start=date(2024, 6, 1),
    )
    assert unlicensed_purchase_phase(row_none, date(2026, 1, 1)) is None

    system = make_system(label="console-ids")
    plant = submitted_plant(system)
    member_client = Client()
    member_client.force_login(system.member)
    today = plant_today()
    day1 = (today - timedelta(days=20)).isoformat()
    day2 = (today - timedelta(days=5)).isoformat()
    url = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/regime/"
    r1 = member_client.post(
        url,
        {
            "operation": "add",
            "revision": None,
            "first_day": day1,
            "licence_kind": "unlicensed",
            "seller": "incumbent_supplier",
            "scheme": "unlicensed_purchase",
            "purchase_start": "2024-06-01",
        },
        content_type="application/json",
    )
    assert r1.status_code == 200, r1.content
    r2 = member_client.post(
        url,
        {
            "operation": "add",
            "revision": 1,
            "first_day": day2,
            "licence_kind": "unlicensed",
            "seller": "none",
            "scheme": "unlicensed_purchase",
            "purchase_start": "2024-06-01",
        },
        content_type="application/json",
    )
    assert r2.status_code == 200, r2.content

    admin_client, _ = verified_admin()
    html_en = admin_client.get(
        reverse("admin:workspace_plant", args=(system.region.pk,)),
        headers={"Accept-Language": "en"},
    ).content.decode()
    assert "1 June 2034" in html_en
    assert "2034-06-01" not in html_en

    ids = re.findall(r'\bid="([^"]+)"', html_en)
    grid_ids = [item for item in ids if "grid_level" in item]
    assert len(grid_ids) >= 6
    assert len(grid_ids) == len(set(grid_ids)), grid_ids


def test_regime_entries_never_recycle_deleted_numbers_and_approval_uses_no_code_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.db import connection

    from pyracast.metering.plant_code_models import LookupOutcome, PlantCodeProposal
    from pyracast.plants import approval as plants_approval
    from pyracast.plants.regime import CorrectRegime
    from tests.support.admin_setup import form_fields

    system = make_system()
    plant = submitted_plant(system)
    today = plant_today()
    day1 = today - timedelta(days=30)
    day2 = today - timedelta(days=10)
    day3 = today - timedelta(days=5)

    save_regime(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        None,
        AddRegime(_row(first_day=day1, seller=SellerKind.SELF)),
    )
    save_regime(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        1,
        AddRegime(_row(first_day=day2, seller=SellerKind.AGGREGATOR)),
    )
    save_regime(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        2,
        DeleteRegime(entry=2),
    )
    after_readd = save_regime(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        3,
        AddRegime(_row(first_day=day2, seller=SellerKind.AGGREGATOR)),
    )
    from pyracast.plants.regime import plant_regime

    loaded = plant_regime(after_readd)
    assert loaded is not None
    assert [row.entry for row in loaded[1]] == [1, 3]

    # A stale edit from rev 2 targeting deleted entry=2 must raise RegimeConflictError.
    with pytest.raises(RegimeConflictError):
        save_regime(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            2,
            CorrectRegime(_row(entry=2, first_day=day3, seller=SellerKind.AGGREGATOR)),
        )

    admin_sys = make_system(label="lock-codes")
    locked_plant = submitted_plant(admin_sys)
    from django.utils import timezone

    PlantCodeProposal.objects.create(
        plant=locked_plant,
        eic="40W0000000000014",
        proposed_by=admin_sys.member,
        proposed_at=timezone.now(),
        origin="workspace",
        outcome=LookupOutcome.MATCHED,
        provider_plant_id=12345,
        settlement_plant_id=12345,
        epias_name="Test Plant",
        offer_realtime_id=12345,
        offer_settlement_id=12345,
        offer_registered_name="Test Plant",
        available_at=timezone.now(),
        looked_up_at=timezone.now(),
    )
    seen_advisory_locks: list[int] = []
    real_approve = plants_approval.approve_region

    def spy_approve(*args: Any, **kwargs: Any) -> Any:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM pg_locks "
                "WHERE locktype = 'advisory' AND pid = pg_backend_pid() AND classid = %s",
                [0x50594549],
            )
            seen_advisory_locks.append(cursor.fetchone()[0])
        return real_approve(*args, **kwargs)

    from pyracast.platform_admin import plant_review

    monkeypatch.setattr(plant_review, "approve_region", spy_approve)
    admin_client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(admin_sys.region.pk,))
    page = admin_client.get(url)
    fields = form_fields(page.content, "approve")
    response = admin_client.post(url, {**fields, "action": "approve"})
    assert response.status_code == 302, response.content
    assert seen_advisory_locks == [0]


def test_a_blank_seller_is_refused_and_a_viewer_reads_no_licence_warnings() -> None:
    from django.contrib.auth.models import User
    from django.db import transaction
    from psycopg.errors import CheckViolation

    from pyracast.accounts.models import Membership, WorkspaceRole
    from pyracast.plants.models import PlantRegime, PlantRegimeRow, RegimeOrigin

    assert list(RegimeOrigin.values) == ["workspace", "platform"]

    system = make_system()
    plant = submitted_plant(system)
    from tests.support.domain import NOW

    regime = PlantRegime.objects.create(
        plant=plant,
        revision=1,
        recorded_at=NOW,
        actor=system.member,
        origin=RegimeOrigin.WORKSPACE,
    )
    with pytest.raises(IntegrityError) as blank_err, transaction.atomic():
        PlantRegimeRow.objects.create(
            regime=regime,
            plant=plant,
            entry=1,
            first_day=date(2026, 1, 1),
            licence_kind=LicenceKind.LICENSED,
            seller=SellerKind.OTHER,
            seller_other="   ",
            field_sources={"licence_kind": "declared", "seller": "declared"},
        )
    assert isinstance(blank_err.value.__cause__, CheckViolation)

    viewer_sys = make_system(label="viewer-redaction")
    viewer_plant = submitted_plant(viewer_sys)
    admin_client = Client()
    admin_client.force_login(viewer_sys.member)
    viewer = User.objects.create_user(username="regime-viewer")
    Membership.objects.create(user=viewer, tenant=viewer_sys.tenant, role=WorkspaceRole.VIEWER)
    viewer_client = Client()
    viewer_client.force_login(viewer)

    today = plant_today()
    saved = admin_client.post(
        f"/api/tenants/{viewer_sys.tenant.pk}/regions/{viewer_sys.region.pk}/plants/{viewer_plant.pk}/regime/",
        {
            "operation": "add",
            "revision": None,
            "first_day": (today - timedelta(days=5)).isoformat(),
            "licence_kind": "licensed",
            "licence_power_mwe": 120.0,
            "seller": "aggregator",
            "scheme": "yekdem",
        },
        content_type="application/json",
    )
    assert saved.status_code == 200, saved.content

    for endpoint in (
        f"/api/tenants/{viewer_sys.tenant.pk}/sites/",
        f"/api/tenants/{viewer_sys.tenant.pk}/regions/{viewer_sys.region.pk}/plants/",
    ):
        admin_data = admin_client.get(endpoint).json()["results"][0]
        admin_plant = admin_data.get("plant", admin_data)
        admin_row = admin_plant["regime"]["rows"][0]
        assert "aggregator_over_100_mw" in admin_row["warnings"]

        viewer_data = viewer_client.get(endpoint).json()["results"][0]
        viewer_plant = viewer_data.get("plant", viewer_data)
        viewer_row = viewer_plant["regime"]["rows"][0]
        assert viewer_row["warnings"] == []


def test_purchase_start_year_bound_and_phase_boundaries() -> None:
    from pyracast.plants.regime import unlicensed_purchase_phase

    # Phase boundaries: day before start -> before, start -> within, tenth anniversary -> after.
    row = _row(
        licence_kind=LicenceKind.UNLICENSED,
        seller=SellerKind.INCUMBENT_SUPPLIER,
        scheme=SchemeKind.UNLICENSED_PURCHASE,
        purchase_start=date(2026, 6, 1),
    )
    assert unlicensed_purchase_phase(row, date(2026, 5, 31)) == ("before", date(2026, 6, 1))
    assert unlicensed_purchase_phase(row, date(2026, 6, 1)) == ("within", date(2036, 6, 1))
    assert unlicensed_purchase_phase(row, date(2036, 5, 31)) == ("within", date(2036, 6, 1))
    assert unlicensed_purchase_phase(row, date(2036, 6, 1)) == ("after", date(2036, 6, 1))

    # Last supported purchase_start year (9989) saves and renders cleanly; 9990 is refused in EN/TR.
    assert ten_years_after(date(9989, 12, 31)) == date(9999, 12, 31)
    system = make_system()
    plant = submitted_plant(system)
    client = Client()
    client.force_login(system.member)
    day = (plant_today() - timedelta(days=1)).isoformat()
    url = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/regime/"

    too_late_en = client.post(
        url,
        {
            "operation": "add",
            "revision": None,
            "first_day": day,
            "licence_kind": "unlicensed",
            "seller": "aggregator",
            "scheme": "unlicensed_purchase",
            "purchase_start": "9990-01-01",
        },
        content_type="application/json",
        headers={"Accept-Language": "en"},
    )
    assert too_late_en.status_code == 400
    assert "purchase_start" in too_late_en.json()["fields"]
    assert "9989" in too_late_en.json()["fields"]["purchase_start"]

    too_late_tr = client.post(
        url,
        {
            "operation": "add",
            "revision": None,
            "first_day": day,
            "licence_kind": "unlicensed",
            "seller": "aggregator",
            "scheme": "unlicensed_purchase",
            "purchase_start": "9990-01-01",
        },
        content_type="application/json",
        headers={"Accept-Language": "tr"},
    )
    assert too_late_tr.status_code == 400
    assert "9989" in too_late_tr.json()["fields"]["purchase_start"]
    assert (
        too_late_tr.json()["fields"]["purchase_start"]
        != too_late_en.json()["fields"]["purchase_start"]
    )

    max_ok = client.post(
        url,
        {
            "operation": "add",
            "revision": None,
            "first_day": day,
            "licence_kind": "unlicensed",
            "seller": "aggregator",
            "scheme": "unlicensed_purchase",
            "purchase_start": "9989-12-31",
        },
        content_type="application/json",
    )
    assert max_ok.status_code == 200, max_ok.content
    plants_read = client.get(f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/")
    assert plants_read.status_code == 200
    assert (
        "aggregator_before_ten_years"
        in plants_read.json()["results"][0]["regime"]["rows"][0]["warnings"]
    )

    admin_client, _ = verified_admin()
    console_read = admin_client.get(f"/admin/plants/{system.region.pk}/")
    assert console_read.status_code == 200
    assert "31 December 9989" in console_read.content.decode()
