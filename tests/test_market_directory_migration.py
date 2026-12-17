from datetime import timedelta
from typing import cast
from uuid import uuid4

import pytest
from django.utils import timezone

from pyracast.epias import EpiasClient
from pyracast.metering.directory_reconcile import reconcile_market_directory
from pyracast.metering.models import (
    DirectoryEdition,
    DirectoryHead,
    DirectoryRefresh,
    EicVerification,
    EpiasConnection,
    EpiasConnectionRevision,
    MarketAccount,
    PlantCodeProposal,
)
from tests.support.domain import NOW
from tests.support.market_directory import check_proposal
from tests.support.metering import PROVIDER_PLANT, FixtureClient, connected
from tests.support.migrations import forward, historical_create, historical_rows, migrate_schema
from tests.support.plant_operations import make_plant

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.usefixtures("leaf")]


@pytest.mark.parametrize("kind", ["look_up_eic", "refresh_settlement_directory"])
def test_existing_service_and_private_decisions_start_without_public_evidence(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    system, plant, linked = connected(monkeypatch)
    _, pending = make_plant(monkeypatch, label="waiting")
    acceptor, accepted = make_plant(monkeypatch, label="accepted")
    _, review = make_plant(monkeypatch, label="review")
    clearer, cleared = make_plant(monkeypatch, label="cleared")
    revision = EpiasConnectionRevision.objects.values().get(connection=linked)
    old = NOW - timedelta(hours=2)
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    apps = migrate_schema(("metering", "0022_meter_evidence"))
    for site in (pending, accepted, review, cleared):
        historical_rows(apps, PlantCodeProposal).filter(plant_id=site.pk).delete()
    code = PROVIDER_PLANT.eic
    failed = historical_create(
        apps,
        PlantCodeProposal,
        plant_id=pending.pk,
        eic=code,
        outcome="failed",
        available_at=old,
        looked_up_at=old,
    )
    retired = historical_create(
        apps,
        PlantCodeProposal,
        plant_id=pending.pk,
        eic=code,
        outcome="failed",
        available_at=old,
        looked_up_at=old,
        retired_at=old,
        resolution="withdrawn",
    )
    for site, member in ((accepted, acceptor.member), (cleared, clearer.member)):
        historical_create(
            apps,
            PlantCodeProposal,
            plant_id=site.pk,
            eic=code,
            outcome="matched",
            available_at=NOW,
            proposed_at=old,
            proposed_by_id=member.pk,
            origin="workspace",
            looked_up_at=old,
            provider_plant_id=7,
            epias_name=PROVIDER_PLANT.name,
            offer_realtime_id=7,
            offer_registered_name=PROVIDER_PLANT.name,
            accepted_by_id=member.pk if site == accepted else None,
            accepted_at=old if site == accepted else None,
            accepted_origin="workspace" if site == accepted else "",
            accepted_eic=code if site == accepted else "",
            accepted_realtime_id=7 if site == accepted else None,
            accepted_registered_name=PROVIDER_PLANT.name if site == accepted else "",
            accepted_version="a" * 64 if site == accepted else "",
        )
    target = historical_create(
        apps, PlantCodeProposal, plant_id=review.pk, eic=code, outcome="not_found", available_at=old
    )
    intent = historical_create(
        apps,
        EicVerification,
        lookup_id=target.pk,
        operator_id=system.admin.pk,
        action="connect",
        expected_eic=code,
        provider_plant_id=7,
        available_at=old,
    )
    running = kind == "refresh_settlement_directory"
    historical_rows(apps, MarketAccount).update_or_create(
        pk=1,
        defaults={
            "kind": kind,
            "work_id": target.pk,
            "reserved_until": None if running else NOW,
            "lease_token": uuid4() if running else None,
            "lease_expires_at": NOW if running else None,
        },
    )
    forward()
    assert {(head.scope, head.current_edition) for head in DirectoryHead.objects.all()} == {
        ("realtime", None),
        ("settlement", None),
    }
    assert not DirectoryEdition.objects.exists()
    assert not DirectoryRefresh.objects.exists()
    assert EpiasConnection.objects.count() == 1
    assert EpiasConnectionRevision.objects.values().get() == revision
    linked.refresh_from_db()
    assert linked.enabled
    assert linked.plant_id == plant.pk
    assert linked.realtime_edition_id is linked.settlement_edition_id is None
    assert MarketAccount.objects.values_list(
        "kind", "work_id", "reserved_until", "lease_token", "lease_expires_at"
    ).get() == ("", None, None, None, None)
    assert EicVerification.objects.get(pk=intent.pk).requested_at == old
    assert PlantCodeProposal.objects.values_list(
        "outcome", "resolution", "retired_at", "looked_up_at"
    ).get(pk=retired.pk) == ("pending", "withdrawn", old, old)
    assert PlantCodeProposal.objects.values_list(
        "outcome", "requested_at", "available_at", "looked_up_at"
    ).get(pk=failed.pk) == ("pending", NOW, NOW, None)
    assert PlantCodeProposal.objects.open().values_list(
        "outcome", "accepted_at", "accepted_version", "requested_at"
    ).get(plant=accepted) == ("matched", old, "a" * 64, old)
    assert PlantCodeProposal.objects.open().get(plant=cleared).accepted_at is None
    reconcile_market_directory(NOW)
    check_proposal(failed.pk, client=cast(EpiasClient, FixtureClient()))
    assert PlantCodeProposal.objects.get(pk=failed.pk).outcome == "matched"
    assert not EicVerification.objects.filter(pk=intent.pk).exists()
    assert EpiasConnection.objects.count() == 1
    before = migrate_schema(("metering", "0022_meter_evidence"))
    assert historical_rows(before, EpiasConnection).get().pk == linked.pk
