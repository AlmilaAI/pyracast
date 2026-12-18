import hashlib
import json
from typing import Any, cast

import pytest
from django.db import transaction
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.epias import EpiasClient, EpiasPlant
from pyracast.metering.directory_models import DirectoryScope
from pyracast.metering.models import EpiasConnection, EpiasConnectionRevision, PlantCodeProposal
from pyracast.metering.plant_codes import DirectoryMatches, connect_proposal, record_proposal_result
from pyracast.orchestration.onboarding import reconcile_production
from tests.support.domain import NOW
from tests.support.market_directory import publish
from tests.support.migrations import forward, historical_rows, migrate, migrate_schema
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)
PREVIOUS = ("metering", "0020_meter_editions")
CODE = "40W0000000000014"


def _original_receipt(row: PlantCodeProposal, link: dict[str, Any]) -> str:
    payload = {
        "connection": link,
        "proposal": {
            "state": "found",
            "code": row.eic,
            "id": row.pk,
            "registered_name": row.epias_name,
            "realtime_id": row.provider_plant_id,
            "settlement_id": row.settlement_plant_id,
            "review_reason": "",
            "manual_error": "",
            "candidates": [],
            "accepted": False,
        },
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def test_migration_validates_open_acceptances_and_preserves_history(
    monkeypatch: pytest.MonkeyPatch,
    leaf: None,
) -> None:
    assert "accepted_eic" in {field.name for field in PlantCodeProposal._meta.fields}
    fixtures = {
        label: make_plant(monkeypatch, label=label)
        for label in (
            "direct",
            "pending",
            "live",
            "restored",
            "wrong",
            "invalid",
            "unconfirmed",
            "retry",
            "cleared",
        )
    }
    old = migrate_schema(PREVIOUS)
    proposals = historical_rows(old, PlantCodeProposal)
    connections = historical_rows(old, EpiasConnection)
    revisions = historical_rows(old, EpiasConnectionRevision)
    saved: dict[str, tuple[int, str]] = {}
    for label, (system, plant) in fixtures.items():
        name = "A" * 300
        identity = 2**31 + 7
        code = {"wrong": "40W000000000788C", "restored": "40W0000000000022"}.get(label, CODE)
        link: dict[str, Any] = {"state": "none"}
        source_id = None
        if label == "live":
            candidates = [
                {"directory": "settlement", "id": i, "name": "Candidate"} for i in (94, 93)
            ]
            connections.create(
                plant_id=plant.pk,
                eic="40W000000000123R",
                name="Live",
                provider_plant_id=82,
                settlement_candidates=candidates,
                connected_by_id=system.admin.pk,
            )
            link = {
                "state": "connected",
                "code": "40W000000000123R",
                "registered_name": "Live",
                "revision": 1,
                "realtime_id": 82,
                "settlement_id": None,
                "settlement_candidates": [["settlement", i, "Candidate"] for i in (93, 94)],
            }
        if label in ("restored", "wrong"):
            reservation = connections.create(
                plant_id=plant.pk,
                eic=code,
                name=name,
                provider_plant_id=identity,
                enabled=False,
                reconnect_required=True,
                disconnect_cause="bin",
                connected_by_id=system.admin.pk,
            )
            revisions.create(
                connection_id=reservation.pk,
                revision=1,
                provider_plant_id=identity,
                eic=code,
                connected_at=NOW,
                meter_period_start=1,
                code_run_start=1,
            )
            source_id = proposals.create(
                plant_id=plant.pk,
                eic=code,
                outcome="matched",
                epias_name=name if label == "restored" else "Different",
                provider_plant_id=identity,
                available_at=NOW,
                accepted_by_id=system.member.pk,
                accepted_at=NOW,
                accepted_origin="workspace",
                accepted_version="b" * 64,
                connected_revision=1,
                retired_at=NOW,
                resolution="connected",
            ).pk
        row = proposals.create(
            plant_id=plant.pk,
            eic=code,
            available_at=NOW,
            looked_up_at=NOW,
            epias_name=name,
            provider_plant_id=identity,
            settlement_plant_id=2**63 - 1,
            outcome="pending" if label in ("retry", "pending") else "matched",
            restored_from_id=source_id,
        )
        receipt = _original_receipt(row, link)
        saved[label] = row.pk, receipt
        if label not in ("unconfirmed", "retry", "cleared"):
            proposals.filter(pk=row.pk).update(
                accepted_by_id=system.member.pk,
                accepted_at=NOW,
                accepted_origin="workspace",
                accepted_version="a" * 64 if label == "invalid" else receipt,
            )
    history = list(proposals.filter(retired_at__isnull=False).order_by("pk").values())
    links = list(connections.order_by("pk").values())
    forward()
    for original in links:
        assert EpiasConnection.objects.values(*original.keys()).get(pk=original["id"]) == original
    proposal_fields = {field.attname for field in PlantCodeProposal._meta.concrete_fields}
    for retired in history:
        retired_row: dict[str, object] = dict(retired)
        kept = [key for key in retired_row if key in proposal_fields]
        assert PlantCodeProposal.objects.values(*kept).get(pk=retired["id"]) == {
            key: retired_row[key] for key in kept
        }
    for label, (pk, receipt) in saved.items():
        row = PlantCodeProposal.objects.open().get(pk=pk)
        assert row.offer_realtime_id == 2**31 + 7
        assert row.offer_registered_name == "A" * 300
        assert row.offer_settlement_id == 2**63 - 1
        if label in ("direct", "pending", "live", "restored"):
            assert row.accepted_eic == row.eic
            assert row.accepted_registered_name == row.offer_registered_name
            assert row.accepted_realtime_id == row.offer_realtime_id
            assert row.accepted_settlement_id == row.offer_settlement_id
            assert row.accepted_by_id == fixtures[label][0].member.pk
            assert row.accepted_at == NOW
            assert row.accepted_origin == "workspace"
            assert row.accepted_version == ("" if label == "restored" else receipt)
        else:
            assert row.accepted_at is None
            assert row.accepted_by_id is None
            assert row.accepted_realtime_id is None
            assert row.accepted_eic == row.accepted_version == row.accepted_origin == ""
    with pytest.raises(ValueError, match=r"[0-9]") as refusal:
        migrate(PREVIOUS)
    assert CODE not in str(refusal.value)
    forward()
    retry = PlantCodeProposal.objects.get(pk=saved["retry"][0])
    with transaction.atomic():
        record_proposal_result(
            retry.plant, None, retry, DirectoryMatches((EpiasPlant(72, CODE, "A" * 300, "A"),)), NOW
        )
    retry.refresh_from_db()
    assert retry.resolution == "replaced"
    replacement = PlantCodeProposal.objects.open().get(plant=retry.plant)
    assert replacement.pk != retry.pk
    system, plant = fixtures["direct"]
    replay = connect_proposal(
        Member(system.member), system.tenant.pk, plant.region_id, plant.pk, *saved["direct"]
    )
    assert replay.proposal.state == "accepted"
    assert not EpiasConnection.objects.filter(plant=plant).exists()

    class Directory:
        def __init__(self, target_code: str) -> None:
            self.target_code = target_code

        def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
            return (EpiasPlant(2**31 + 7, self.target_code, "A" * 300, "A"),)

        def list_settlement_plants(
            self, *, deadline: float | None = None
        ) -> tuple[EpiasPlant, ...]:
            return (EpiasPlant(2**63 - 1, self.target_code, "A" * 300, "A"),)

    monkeypatch.setattr(timezone, "now", lambda: NOW)
    connected: list[int] = []
    for target_code in (CODE, "40W0000000000022"):
        for scope in DirectoryScope:
            assert (
                publish(scope, cast(EpiasClient, Directory(target_code)), NOW).status == "succeeded"
            )
        connected.extend(reconcile_production())
    assert saved["direct"][0] in connected
    assert saved["restored"][0] in connected


def test_migration_rejects_restricted_and_unmatched_acceptances(
    monkeypatch: pytest.MonkeyPatch, leaf: None
) -> None:
    cases = ("manual", "platform", "stopped", "changed", "unnamed", "failed", "new")
    fixtures = {label: make_plant(monkeypatch, label=label) for label in cases}
    old = migrate_schema(PREVIOUS)
    proposals = historical_rows(old, PlantCodeProposal)
    connections = historical_rows(old, EpiasConnection)
    for label, (system, plant) in fixtures.items():
        if label == "new":
            proposals.create(plant_id=plant.pk, eic=CODE, available_at=NOW)
            continue
        if label in ("stopped", "changed"):
            connections.create(
                plant_id=plant.pk,
                eic=CODE if label == "stopped" else "40W000000000123R",
                name="Solar",
                provider_plant_id=71,
                enabled=False,
                reconnect_required=True,
                disconnect_cause="operator" if label == "stopped" else "bin",
                connected_by_id=system.admin.pk,
            )
        row = proposals.create(
            plant_id=plant.pk,
            eic="40W000000000123R" if label == "changed" else CODE,
            outcome="failed" if label == "failed" else "matched",
            provider_plant_id=72,
            epias_name=" " if label == "unnamed" else "Solar",
            available_at=NOW,
            manual_only=label == "manual",
        )
        proposals.filter(pk=row.pk).update(
            accepted_by_id=system.member.pk,
            accepted_origin="platform" if label == "platform" else "workspace",
            accepted_at=NOW,
            accepted_version=_original_receipt(row, {"state": "none"}),
        )
    forward()
    open_count = PlantCodeProposal.objects.open().count()
    assert open_count == len(cases)
    assert not PlantCodeProposal.objects.filter(accepted_at__isnull=False).exists()
    assert set(
        PlantCodeProposal.objects.filter(offer_realtime_id=72).values_list("plant_id", flat=True)
    ) == {fixtures[label][1].pk for label in ("manual", "platform", "stopped", "changed")}
