from datetime import date, timedelta
from decimal import Decimal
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
    BalanceGroupMembership,
    GridLevel,
    LicenceKind,
    Plant,
    PlantSubmission,
    RegimeEvidenceKind,
    SchemeKind,
    SellerKind,
    SubscriberGroup,
)
from pyracast.plants.participant import (
    MarketParticipantConflictError,
    save_balance_group_membership,
    save_participant,
)
from pyracast.plants.regime import (
    AddRegime,
    ConsumptionSiteSpec,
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
from tests.support.admin_setup import admin_system, submitted_plant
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


def _site(**overrides: Any) -> ConsumptionSiteSpec:
    base: dict[str, Any] = {"name": "Main Plant"}
    base.update(overrides)
    return ConsumptionSiteSpec(**base)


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
        (_row(consumption_sites=(_site(),)), "consumption_sites"),
        (
            _row(
                licence_kind=LicenceKind.UNLICENSED,
                seller=SellerKind.INCUMBENT_SUPPLIER,
                licence_power_mwe=5.0,
            ),
            "licence_power_mwe",
        ),
        (
            _row(
                licence_kind=LicenceKind.UNLICENSED,
                seller=SellerKind.INCUMBENT_SUPPLIER,
                licence_power_mwm=5.0,
            ),
            "licence_power_mwm",
        ),
        (_row(licence_power_mwe=0.0), "licence_power_mwe"),
        (_row(connection_power_mw=-1.0), "connection_power_mw"),
        (_row(aggregator_name="Agg Co"), "aggregator_name"),
        (_row(aggregator_code="AGG-1"), "aggregator_code"),
        (_row(seller_other="Broker"), "seller_other"),
        (_row(imbalance_cost_share_pct=Decimal("10")), "imbalance_cost_share_pct"),
        (
            _row(seller=SellerKind.AGGREGATOR, imbalance_cost_share_pct=Decimal("120")),
            "imbalance_cost_share_pct",
        ),
        (
            _row(
                seller=SellerKind.AGGREGATOR,
                seller_fee_per_mwh=Decimal("-1"),
                seller_fee_currency="TRY",
            ),
            "seller_fee_per_mwh",
        ),
        (
            _row(
                seller=SellerKind.AGGREGATOR,
                seller_fee_per_mwh=Decimal("5"),
                seller_fee_currency="123",
            ),
            "seller_fee_currency",
        ),
        (
            _row(
                seller=SellerKind.AGGREGATOR,
                seller_fee_per_mwh=None,
                seller_fee_currency="TRY",
            ),
            "seller_fee_currency",
        ),
        (_row(scheme=SchemeKind.MARKET, scheme_other="Custom"), "scheme_other"),
        (
            _row(scheme=SchemeKind.YEKDEM, has_scheme_addition=False, scheme_addition="Domestic"),
            "scheme_addition",
        ),
        (_row(grid_level="unknown"), "grid_level"),
        (
            _row(
                licence_kind=LicenceKind.UNLICENSED,
                seller=SellerKind.INCUMBENT_SUPPLIER,
                feeds_consumer_at_connection_point=True,
                consumption_sites=tuple(_site(name=f"Site {i}") for i in range(51)),
            ),
            "consumption_sites",
        ),
        (
            _row(
                licence_kind=LicenceKind.UNLICENSED,
                seller=SellerKind.INCUMBENT_SUPPLIER,
                feeds_consumer_at_connection_point=True,
                consumption_sites=(_site(name=""),),
            ),
            "consumption_sites.0.name",
        ),
        (
            _row(
                licence_kind=LicenceKind.UNLICENSED,
                seller=SellerKind.INCUMBENT_SUPPLIER,
                feeds_consumer_at_connection_point=True,
                consumption_sites=(_site(subscriber_group="unknown"),),
            ),
            "consumption_sites.0.subscriber_group",
        ),
        (
            _row(
                licence_kind=LicenceKind.UNLICENSED,
                seller=SellerKind.INCUMBENT_SUPPLIER,
                feeds_consumer_at_connection_point=True,
                consumption_sites=(
                    _site(
                        subscriber_group=SubscriberGroup.INDUSTRIAL,
                        subscriber_group_other="Extra",
                    ),
                ),
            ),
            "consumption_sites.0.subscriber_group_other",
        ),
        (
            _row(
                licence_kind=LicenceKind.UNLICENSED,
                seller=SellerKind.INCUMBENT_SUPPLIER,
                feeds_consumer_at_connection_point=True,
                consumption_sites=(_site(voltage_level="unknown"),),
            ),
            "consumption_sites.0.voltage_level",
        ),
        (
            _row(
                licence_kind=LicenceKind.UNLICENSED,
                seller=SellerKind.INCUMBENT_SUPPLIER,
                feeds_consumer_at_connection_point=True,
                consumption_sites=(_site(tariff_time_structure="unknown"),),
            ),
            "consumption_sites.0.tariff_time_structure",
        ),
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
    assert set(r.json()["fields"]) == {"revision", "entry", "first_day", "licence_kind", "seller"}
    assert (
        r.json()["fields"]["licence_kind"] == "Choose whether the plant is licensed or unlicensed."
    )
    assert r.json()["fields"]["seller"] == "Choose who sells the electricity."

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
    system = admin_system("console-errors")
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


def test_participant_and_balance_group_validation_conflicts_and_overlap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = make_system()
    client = Client()
    client.force_login(system.member)
    part_url = f"/api/tenants/{system.tenant.pk}/market-participant/"
    bg_url = f"/api/tenants/{system.tenant.pk}/market-participant/balance-groups/"

    # Direct validation errors on save_participant.
    with pytest.raises(DomainError) as bad_org:
        save_participant(
            Member(system.member),
            system.tenant.pk,
            expected_revision=0,
            organization_id=0,
            name=None,
        )
    assert bad_org.value.field == "organization_id"

    with pytest.raises(DomainError) as bad_rev:
        save_participant(
            Member(system.member),
            system.tenant.pk,
            expected_revision=5,
            organization_id=100,
            name=None,
        )
    assert bad_rev.value.field == "expected_revision"

    # Save with organization_id only (name=None) covers _participant_sources False branch.
    saved = client.put(
        part_url,
        {"expected_revision": 0, "organization_id": "100", "name": None},
        content_type="application/json",
    )
    assert saved.status_code == 200
    assert saved.json()["revision"] == 1
    assert saved.json()["field_sources"] == {"organization_id": "declared"}

    # Update existing participant (revision 1 -> 2).
    updated = client.put(
        part_url,
        {"expected_revision": 1, "organization_id": "100", "name": "Sunfield AS"},
        content_type="application/json",
    )
    assert updated.status_code == 200
    assert updated.json()["revision"] == 2

    # Stale expected_revision on PUT -> 409 with current.
    stale_put = client.put(
        part_url,
        {"expected_revision": 1, "organization_id": "200", "name": "Other Co"},
        content_type="application/json",
    )
    assert stale_put.status_code == 409
    assert stale_put.json()["code"] == ErrorCode.PARTICIPANT_CHANGED
    assert stale_put.json()["current"]["revision"] == 2

    # Balance group serializer validation errors.
    r = client.post(
        bg_url,
        {"operation": "revoke", "expected_revision": 1, "membership_id": 1, "group_name": "X"},
        content_type="application/json",
    )
    assert r.status_code == 400
    r = client.post(
        bg_url,
        {"operation": "revoke", "expected_revision": 1},
        content_type="application/json",
    )
    assert r.status_code == 400
    assert "membership_id" in r.json()["fields"]
    r = client.post(
        bg_url,
        {"operation": "add", "expected_revision": 1},
        content_type="application/json",
    )
    assert r.status_code == 400
    assert "starts_on" in r.json()["fields"]
    r = client.post(
        bg_url,
        {"operation": "correct", "expected_revision": 1},
        content_type="application/json",
    )
    assert r.status_code == 400
    assert set(r.json()["fields"]) == {"starts_on", "membership_id"}

    # Direct validation errors on save_balance_group_membership.
    invalid_cases: list[tuple[dict[str, Any], str]] = [
        (
            {"expected_revision": 9, "operation": "add", "starts_on": date(2026, 1, 1)},
            "expected_revision",
        ),
        ({"expected_revision": 1, "operation": "add", "starts_on": None}, "starts_on"),
        (
            {
                "expected_revision": 1,
                "operation": "add",
                "starts_on": date(2026, 5, 1),
                "ends_before": date(2026, 5, 1),
            },
            "ends_before",
        ),
        (
            {
                "expected_revision": 1,
                "operation": "add",
                "starts_on": date(2026, 5, 1),
                "damping_pct": Decimal("101"),
            },
            "damping_pct",
        ),
        ({"expected_revision": 2, "operation": "correct", "membership_id": None}, "membership_id"),
        (
            {"expected_revision": 2, "operation": "correct", "membership_id": 1, "starts_on": None},
            "starts_on",
        ),
        (
            {
                "expected_revision": 2,
                "operation": "correct",
                "membership_id": 999999,
                "starts_on": date(2026, 2, 1),
            },
            "membership_id",
        ),
        ({"expected_revision": 2, "operation": "revoke", "membership_id": None}, "membership_id"),
        ({"expected_revision": 2, "operation": "bogus"}, "operation"),
    ]
    for kwargs, field in invalid_cases:
        with pytest.raises(DomainError) as exc:
            save_balance_group_membership(Member(system.member), system.tenant.pk, **kwargs)
        assert exc.value.field == field

    # Stale add -> 409.
    stale_add = client.post(
        bg_url,
        {"operation": "add", "expected_revision": 1, "starts_on": "2026-01-01"},
        content_type="application/json",
    )
    assert stale_add.status_code == 409

    # Add two non-overlapping periods, then trigger BALANCE_GROUP_OVERLAP on add and correct.
    bg1 = client.post(
        bg_url,
        {
            "operation": "add",
            "expected_revision": 2,
            "starts_on": "2026-01-01",
            "ends_before": "2026-06-01",
            "group_name": "First",
        },
        content_type="application/json",
    )
    assert bg1.status_code == 200
    bg1_id = bg1.json()["balance_groups"][0]["id"]

    bg2 = client.post(
        bg_url,
        {
            "operation": "add",
            "expected_revision": 3,
            "starts_on": "2026-06-01",
            "ends_before": "2026-12-01",
            "group_name": "Second",
        },
        content_type="application/json",
    )
    assert bg2.status_code == 200
    bg2_id = next(g["id"] for g in bg2.json()["balance_groups"] if g["group_name"] == "Second")

    overlap_add = client.post(
        bg_url,
        {
            "operation": "add",
            "expected_revision": 4,
            "starts_on": "2026-03-01",
            "ends_before": "2026-04-01",
        },
        content_type="application/json",
    )
    assert overlap_add.status_code == 400
    assert overlap_add.json()["code"] == ErrorCode.BALANCE_GROUP_OVERLAP

    overlap_correct = client.post(
        bg_url,
        {
            "operation": "correct",
            "expected_revision": 4,
            "membership_id": bg2_id,
            "starts_on": "2026-05-01",
            "ends_before": "2026-12-01",
        },
        content_type="application/json",
    )
    assert overlap_correct.status_code == 400
    assert overlap_correct.json()["code"] == ErrorCode.BALANCE_GROUP_OVERLAP

    # Stale correct and stale revoke -> 409.
    stale_correct = client.post(
        bg_url,
        {
            "operation": "correct",
            "expected_revision": 2,
            "membership_id": bg2_id,
            "starts_on": "2026-07-01",
            "ends_before": "2026-12-01",
        },
        content_type="application/json",
    )
    assert stale_correct.status_code == 409

    stale_revoke = client.post(
        bg_url,
        {"operation": "revoke", "expected_revision": 2, "membership_id": bg1_id},
        content_type="application/json",
    )
    assert stale_revoke.status_code == 409

    # Revoke bg1, then attempting to correct the already-revoked bg1 -> 409.
    revoked = client.post(
        bg_url,
        {"operation": "revoke", "expected_revision": 4, "membership_id": bg1_id},
        content_type="application/json",
    )
    assert revoked.status_code == 200
    with pytest.raises(MarketParticipantConflictError):
        save_balance_group_membership(
            Member(system.member),
            system.tenant.pk,
            expected_revision=5,
            operation="correct",
            membership_id=bg1_id,
            starts_on=date(2026, 2, 1),
        )

    # Unrelated IntegrityError from create is re-raised, not misclassified as overlap.
    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise IntegrityError("unexpected db constraint")

    monkeypatch.setattr(BalanceGroupMembership.objects, "create", _boom)
    with pytest.raises(IntegrityError):
        save_balance_group_membership(
            Member(system.member),
            system.tenant.pk,
            expected_revision=5,
            operation="add",
            starts_on=date(2027, 1, 1),
        )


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


def test_scheme_details_are_constrained_in_python_and_postgresql() -> None:
    from django.db import transaction
    from psycopg.errors import CheckViolation

    from pyracast.plants.models import PlantRegime, PlantRegimeRow, RegimeOrigin

    for row, field in (
        (_row(scheme=None, scheme_version="2026"), "scheme_version"),
        (_row(scheme=None, scheme_ends_on=date(2034, 12, 31)), "scheme_ends_on"),
        (_row(scheme=None, has_scheme_addition=False), "has_scheme_addition"),
        (_row(scheme=SchemeKind.MARKET, scheme_version="2026"), "scheme_version"),
        (_row(scheme=SchemeKind.MARKET, scheme_ends_on=date(2034, 12, 31)), "scheme_ends_on"),
        (_row(scheme=SchemeKind.MARKET, has_scheme_addition=True), "has_scheme_addition"),
        (
            _row(
                licence_kind=LicenceKind.UNLICENSED,
                seller=SellerKind.INCUMBENT_SUPPLIER,
                scheme=SchemeKind.UNLICENSED_PURCHASE,
                scheme_version="2026",
            ),
            "scheme_version",
        ),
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
            "scheme_version": "CB7189",
        },
        {
            "licence_kind": LicenceKind.LICENSED,
            "seller": SellerKind.SELF,
            "scheme": None,
            "scheme_ends_on": date(2034, 12, 31),
        },
        {
            "licence_kind": LicenceKind.LICENSED,
            "seller": SellerKind.SELF,
            "scheme": SchemeKind.MARKET,
            "has_scheme_addition": False,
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
        "other",
    ]
    system = admin_system("evidence-kinds")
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


def test_organization_id_enforces_max_market_id_bound() -> None:
    from pyracast.epias import MAX_MARKET_ID

    system = make_system()
    client = Client()
    client.force_login(system.member)
    overflow = MAX_MARKET_ID + 1
    response = client.put(
        f"/api/tenants/{system.tenant.pk}/market-participant/",
        {"expected_revision": 0, "organization_id": str(overflow), "name": "Too Big"},
        content_type="application/json",
    )
    assert response.status_code == 400, response.content
    assert "organization_id" in response.json()["fields"]

    with pytest.raises(DomainError) as exc:
        save_participant(
            Member(system.member),
            system.tenant.pk,
            expected_revision=0,
            organization_id=overflow,
            name="Too Big",
        )
    assert exc.value.field == "organization_id"


def test_organization_id_round_trips_above_js_safe_integer_as_decimal_text() -> None:
    from pyracast.epias import MAX_MARKET_ID

    system = make_system()
    client = Client()
    client.force_login(system.member)
    url = f"/api/tenants/{system.tenant.pk}/market-participant/"
    large_id = "9007199254740993"

    saved = client.put(
        url,
        {"expected_revision": 0, "organization_id": large_id, "name": "Large ID Co"},
        content_type="application/json",
    )
    assert saved.status_code == 200, saved.content
    assert saved.json()["organization_id"] == large_id
    assert isinstance(saved.json()["organization_id"], str)

    loaded = client.get(url)
    assert loaded.status_code == 200
    assert loaded.json()["organization_id"] == large_id
    assert isinstance(loaded.json()["organization_id"], str)

    # Max 64-bit positive ID accepted as text; blank clears to null; bad text/numbers refused.
    max_saved = client.put(
        url,
        {"expected_revision": 1, "organization_id": str(MAX_MARKET_ID), "name": "Max ID Co"},
        content_type="application/json",
    )
    assert max_saved.status_code == 200, max_saved.content
    assert max_saved.json()["organization_id"] == str(MAX_MARKET_ID)

    cleared = client.put(
        url,
        {"expected_revision": 2, "organization_id": "   ", "name": "Cleared ID Co"},
        content_type="application/json",
    )
    assert cleared.status_code == 200, cleared.content
    assert cleared.json()["organization_id"] is None

    for bad_value in ("0", "00123", "-5", "abc", str(MAX_MARKET_ID + 1), 1234, True):
        bad = client.put(
            url,
            {"expected_revision": 3, "organization_id": bad_value, "name": "Bad ID"},
            content_type="application/json",
        )
        assert bad.status_code == 400, (bad_value, bad.content)
        assert "organization_id" in bad.json()["fields"]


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

    system = admin_system("console-ids")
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

    admin_sys = admin_system("lock-codes")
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

    from pyracast.forecasts.validation import validate_binding
    from pyracast.platform_admin import plant_review
    from tests.support.domain import NOW, FakeAdapter

    validate_binding(admin_sys.admin, admin_sys.binding.pk, FakeAdapter(), NOW)
    monkeypatch.setattr(plant_review, "approve_region", spy_approve)
    admin_client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(admin_sys.region.pk,))
    page = admin_client.get(url)
    fields = form_fields(page.content, "approve")
    response = admin_client.post(url, {**fields, "action": "approve"})
    assert response.status_code == 302, response.content
    assert seen_advisory_locks == [0]


def test_model_hardening_invariants_and_viewer_redacts_commercial_terms() -> None:
    from django.contrib.auth.models import User
    from django.contrib.postgres.constraints import ExclusionConstraint
    from django.db import connection, models, transaction
    from psycopg.errors import CheckViolation

    from pyracast.accounts.models import Membership, WorkspaceRole
    from pyracast.plants.models import (
        MarketParticipant,
        PlantRegime,
        PlantRegimeRow,
        RegimeOrigin,
    )

    # S11 invariants.
    assert list(RegimeOrigin.values) == ["workspace", "platform"]
    assert MarketParticipant._meta.get_field("updated_by").null is False
    assert MarketParticipant._meta.get_field("updated_by").remote_field.on_delete is models.PROTECT
    assert BalanceGroupMembership._meta.get_field("recorded_by").null is False
    assert (
        BalanceGroupMembership._meta.get_field("recorded_by").remote_field.on_delete
        is models.PROTECT
    )
    excl = next(
        c
        for c in BalanceGroupMembership._meta.constraints
        if c.name == "balancegroupmembership_period_excl"
    )
    assert isinstance(excl, ExclusionConstraint)
    assert excl.expressions[0][0] == "participant"

    # DB rejects NaN fee and whitespace-only text values.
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
    with pytest.raises(IntegrityError) as nan_err, transaction.atomic(), connection.cursor() as cur:
        cur.execute(
            """
            INSERT INTO plants_plantregimerow
                (regime_id, plant_id, entry, first_day, licence_kind, seller,
                 seller_fee_per_mwh, seller_fee_currency, field_sources)
            VALUES (%s, %s, 1, '2026-01-01', 'licensed', 'aggregator',
                    'NaN'::numeric, 'TRY',
                    '{"licence_kind":"declared","seller":"declared"}'::jsonb)
            """,
            [regime.pk, plant.pk],
        )
    assert isinstance(nan_err.value.__cause__, CheckViolation)

    with pytest.raises(IntegrityError) as blank_err, transaction.atomic():
        PlantRegimeRow.objects.create(
            regime=regime,
            plant=plant,
            entry=2,
            first_day=date(2026, 1, 2),
            licence_kind=LicenceKind.LICENSED,
            seller=SellerKind.AGGREGATOR,
            aggregator_name="   ",
            field_sources={"licence_kind": "declared", "seller": "declared"},
        )
    assert isinstance(blank_err.value.__cause__, CheckViolation)

    # V2 & V4: viewer does not receive commercial terms or warnings on GET /sites/ or GET /plants/.
    viewer_sys = admin_system("viewer-redaction")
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
            "aggregator_name": "Alpha Agg",
            "imbalance_cost_share_pct": "12.5",
            "seller_fee_per_mwh": "45.0",
            "seller_fee_currency": "TRY",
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
        assert admin_row["imbalance_cost_share_pct"] == "12.5000"
        assert admin_row["seller_fee_per_mwh"] == "45.000000"
        assert admin_row["seller_fee_currency"] == "TRY"
        assert "aggregator_over_100_mw" in admin_row["warnings"]

        viewer_data = viewer_client.get(endpoint).json()["results"][0]
        viewer_plant = viewer_data.get("plant", viewer_data)
        viewer_row = viewer_plant["regime"]["rows"][0]
        assert viewer_row["imbalance_cost_share_pct"] is None
        assert viewer_row["seller_fee_per_mwh"] is None
        assert viewer_row["seller_fee_currency"] is None
        assert "imbalance_cost_share_pct" not in viewer_row["field_sources"]
        assert "seller_fee_per_mwh" not in viewer_row["field_sources"]
        assert "seller_fee_currency" not in viewer_row["field_sources"]
        assert viewer_row["warnings"] == []


def test_db_rejects_zero_seller_fee_with_null_currency() -> None:
    from django.db import transaction
    from psycopg.errors import CheckViolation

    from pyracast.plants.models import PlantRegime, PlantRegimeRow, RegimeOrigin
    from tests.support.domain import NOW

    system = make_system()
    plant = submitted_plant(system)
    regime = PlantRegime.objects.create(
        plant=plant,
        revision=1,
        recorded_at=NOW,
        actor=system.member,
        origin=RegimeOrigin.WORKSPACE,
    )
    with pytest.raises(IntegrityError) as raised, transaction.atomic():
        PlantRegimeRow.objects.create(
            regime=regime,
            plant=plant,
            entry=1,
            first_day=date(2026, 1, 1),
            licence_kind=LicenceKind.LICENSED,
            seller=SellerKind.AGGREGATOR,
            seller_fee_per_mwh=Decimal("0"),
            seller_fee_currency=None,
            field_sources={
                "licence_kind": "declared",
                "seller": "declared",
                "seller_fee_per_mwh": "declared",
            },
        )
    assert isinstance(raised.value.__cause__, CheckViolation)
    assert raised.value.__cause__.diag.constraint_name == "plantregimerow_fee_currency_chk"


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
