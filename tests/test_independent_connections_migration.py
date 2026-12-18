from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import cast

import psycopg
import pytest
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.background.failures import BACK_OFF, ItemsFailedError
from pyracast.epias import EpiasClient, EpiasPlant
from pyracast.metering.code_state import workspace_code_state
from pyracast.metering.directory_models import DirectoryEdition, DirectoryHead, DirectoryScope
from pyracast.metering.directory_reconcile import reconcile_market_directory
from pyracast.metering.models import (
    EicVerification,
    EpiasCollectionJob,
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasMeterEvidence,
    MeterCollection,
    MeterPeriod,
    MeterRequirement,
    MeterSubscription,
    OfficialResource,
    OfficialSubscription,
    PlantCodeProposal,
)
from pyracast.orchestration.dispatcher import _schedule_market
from pyracast.plants.approval import decide_review
from pyracast.plants.events import DisconnectCause
from pyracast.plants.models import Plant, PlantConfiguration
from pyracast.regions.models import Region, RegionLocationChangeRequest
from pyracast.regions.operations import request_location_change
from pyracast.trash import trash_region
from tests.support.domain import NOW, System
from tests.support.market_directory import UNRELATED, publish
from tests.support.meter_periods import CODE, OTHER_CODE, Meter, attach, detach
from tests.support.migrations import (
    forward,
    historical_create,
    historical_state,
    migrate,
    migrate_schema,
)
from tests.support.plant_operations import make_plant

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.usefixtures("leaf")]

BEFORE = ("metering", "0026_market_dispatch_cleanup")


class _DirectoryStub:
    def __init__(
        self, realtime: tuple[EpiasPlant, ...], settlement: tuple[EpiasPlant, ...]
    ) -> None:
        self._realtime = realtime
        self._settlement = settlement

    def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
        return self._realtime

    def list_settlement_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
        return self._settlement


def _publish_editions(
    realtime: tuple[EpiasPlant, ...],
    now: datetime,
    settlement: tuple[EpiasPlant, ...] = (UNRELATED,),
) -> tuple[DirectoryEdition, DirectoryEdition]:
    client = cast(EpiasClient, _DirectoryStub(realtime, settlement))
    rt = publish(DirectoryScope.REALTIME, client, now).published_edition
    st = publish(DirectoryScope.SETTLEMENT, client, now).published_edition
    assert rt is not None
    assert st is not None
    return rt, st


def _inventory() -> dict[str, list[object]]:
    return {
        model._meta.label: list(model._default_manager.order_by("pk").values())
        for model in (
            Region,
            RegionLocationChangeRequest,
            Plant,
            PlantConfiguration,
            EpiasConnection,
            EpiasConnectionRevision,
            EpiasMeterEvidence,
            DirectoryHead,
            DirectoryEdition,
            MeterCollection,
            MeterPeriod,
            MeterRequirement,
            MeterSubscription,
            OfficialResource,
            OfficialSubscription,
            historical_state(BEFORE).get_model("metering", "PlantCodeProposal"),
            EicVerification,
        )
    }


def _cutover() -> None:
    before = _inventory()
    with CaptureQueriesContext(connection) as queries:
        forward()
    assert _inventory() == before
    assert not PlantCodeProposal.objects.filter(accepted_receipt_digest__isnull=False).exists()
    statements = [query["sql"] for query in queries]
    assert not any(
        sql.startswith(("UPDATE ", "INSERT INTO ", "DELETE FROM "))
        and "django_migrations" not in sql
        for sql in statements
    )
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass('epiasconnection_held_code_uniq')")
        assert cursor.fetchone() == (None,)
        cursor.execute(
            "SELECT tgname, tgenabled, provolatile, tgdeferrable, tginitdeferred "
            "FROM pg_trigger JOIN pg_proc ON tgfoid = pg_proc.oid "
            "WHERE tgname IN ("
            "'epiasconnectionrevision_meter_period_guard', "
            "'epiasmeterevidence_insert_guard', "
            "'epiasconnectionrevision_opening_evidence_chk'"
            ") ORDER BY tgname"
        )
        assert cursor.fetchall() == [
            ("epiasconnectionrevision_meter_period_guard", "O", "v", False, False),
            ("epiasconnectionrevision_opening_evidence_chk", "O", "v", True, True),
            ("epiasmeterevidence_insert_guard", "O", "v", False, False),
        ]
    install = next(
        i for i, sql in enumerate(statements) if "FOR UPDATE" in sql and "parent_revision" in sql
    )
    drop = next(
        i for i, sql in enumerate(statements) if "DROP INDEX" in sql and "held_code_uniq" in sql
    )
    assert install < drop
    assert "COMMIT" not in statements[install:drop]


@pytest.mark.parametrize("populated", [False, True])
def test_cutover_preserves_every_connection_disposition_and_reverses(
    monkeypatch: pytest.MonkeyPatch, populated: bool
) -> None:
    if populated:
        for enabled in (True, False):
            for reconnect in (True, False):
                for cause in ("", *DisconnectCause.values):
                    if enabled and cause:
                        continue
                    label = f"state-{enabled}-{reconnect}-{cause}"
                    _, plant = make_plant(monkeypatch, label=label)
                    EpiasConnection.objects.create(
                        plant=plant,
                        provider_plant_id=7,
                        enabled=enabled,
                        reconnect_required=reconnect,
                        disconnect_cause=cause,
                        eic=f"40X{plant.pk:013d}",
                    )
        live, primary = make_plant(monkeypatch, label="live", mounting_type="tracking")
        lab, secondary = make_plant(monkeypatch, label="lab", mounting_type="tracking")
        attach(monkeypatch, primary, live.admin, NOW)
        assert decide_review(lab.admin, secondary.region_id, "suspend", reason="Review")
        trash_region(Member(lab.member), lab.tenant.pk, secondary.region_id)
        request_location_change(
            Member(live.member),
            primary.region_id,
            live.tenant.pk,
            latitude=41,
            longitude=29,
            expected_revision=primary.region.revision,
        )
        migrate(BEFORE)
        historical = EpiasConnection.objects.create(
            plant=secondary, provider_plant_id=7, enabled=False, eic=CODE, revision=2
        )
        for meter in (historical, EpiasConnection.objects.get(plant=primary), historical):
            revision = EpiasConnectionRevision.objects.filter(connection=meter).count() + 1
            EpiasConnectionRevision.objects.create(
                connection=meter,
                revision=revision,
                provider_plant_id=meter.provider_plant_id,
                eic=CODE,
                meter_period_start=revision,
                code_run_start=revision,
                connected_at=NOW,
            )
    else:
        migrate(BEFORE)
    _cutover()
    before = _inventory()
    migrate(BEFORE)
    assert _inventory() == before
    _cutover()


def _confirmed(
    system: System,
    plant: Plant,
    code: str = CODE,
    *,
    provider_plant_id: int = 7,
    realtime: DirectoryEdition | None = None,
    settlement: DirectoryEdition | None = None,
) -> PlantCodeProposal:
    proposal = PlantCodeProposal.objects.create(
        plant=plant,
        eic=code,
        outcome="matched",
        epias_name="Solar",
        provider_plant_id=provider_plant_id,
        proposed_by=system.member,
        proposed_at=NOW,
        origin="workspace",
        requested_at=NOW,
        available_at=NOW,
        looked_up_at=NOW,
        realtime_edition=realtime,
        settlement_edition=settlement,
    )
    proposal.freeze_offer()
    proposal.save()
    proposal.accepted_version = workspace_code_state(plant).version
    proposal.accepted_eic = code
    proposal.accepted_realtime_id = provider_plant_id
    proposal.accepted_registered_name = "Solar"
    proposal.accepted_by = system.member
    proposal.accepted_origin = "workspace"
    proposal.accepted_at = NOW
    proposal.save()
    return proposal


def test_zero_and_duplicate_revisions_are_refused_before_and_after_cutover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    meter = attach(monkeypatch, plant, system.admin, NOW)
    migrate(BEFORE)

    def refusal(revision: int) -> psycopg.IntegrityError:
        with pytest.raises(IntegrityError) as error, transaction.atomic():
            EpiasConnectionRevision.objects.create(
                connection=meter,
                revision=revision,
                meter_period_start=revision,
                code_run_start=revision,
                provider_plant_id=7,
                eic="EIC",
                connected_at=NOW,
            )
        cause = error.value.__cause__
        assert isinstance(cause, psycopg.IntegrityError)
        return cause

    zero = refusal(0)
    assert zero.sqlstate == "23514"
    assert zero.diag.constraint_name in {
        "epiasconnectionrevision_revision_chk",
        "epiasconnectionrevision_meter_period_start_chk",
        "epiasconnectionrevision_code_run_start_chk",
    }
    duplicate = refusal(1)
    assert duplicate.sqlstate == "23505"
    assert duplicate.diag.constraint_name == "epiasconnectionrevision_connection_revision_uniq"

    _cutover()
    zero = refusal(0)
    assert zero.sqlstate == "23514"
    assert (
        zero.diag.message_primary == "EPIAS connection revision must match the connection revision"
    )
    duplicate = refusal(1)
    assert duplicate.sqlstate == "23514"
    assert duplicate.diag.message_primary == "EPIAS revisions of a connection advance in order"


def test_first_dispatch_cannot_overwrite_history_ahead_of_the_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    rt, st = _publish_editions((EpiasPlant(7, CODE, "Solar", "Solar"), UNRELATED), NOW)
    system, plant = make_plant(monkeypatch, label="ahead")
    meter = EpiasConnection.objects.create(
        plant=plant,
        revision=2,
        provider_plant_id=7,
        eic=CODE,
        enabled=False,
        disconnect_cause="code_removed",
    )
    proposal = _confirmed(system, plant, realtime=rt, settlement=st)
    waiting = _confirmed(*make_plant(monkeypatch, label="waiting"), realtime=rt, settlement=st)
    migrate(BEFORE)
    revisions = EpiasConnectionRevision.objects.filter(connection=meter).order_by("revision")
    for revision in (1, 2, 3):
        EpiasConnectionRevision.objects.create(
            connection=meter,
            revision=revision,
            meter_period_start=1,
            code_run_start=1,
            provider_plant_id=7,
            eic=CODE,
            connected_at=NOW,
        )
    history = list(revisions.values())
    _cutover()

    with pytest.raises(ItemsFailedError) as failed:
        _schedule_market(NOW)
    assert failed.value.count == 1
    meter.refresh_from_db()
    proposal.refresh_from_db()
    assert (meter.enabled, meter.reconnect_required, meter.revision) == (False, False, 2)
    assert list(revisions.values()) == history
    assert not EpiasCollectionJob.objects.filter(connection=meter).exists()
    assert proposal.retired_at is None
    assert proposal.accepted_at == NOW
    assert proposal.available_at == NOW + BACK_OFF
    assert EpiasConnection.objects.get(plant=waiting.plant).enabled


def test_historical_unknown_settlement_is_not_borrowed_by_a_changed_realtime_meter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    meter = attach(monkeypatch, plant, system.admin, NOW, Meter(7))
    migrate(BEFORE)
    evidence = EpiasMeterEvidence.objects.filter(connection=meter)
    evidence.delete()
    seed = evidence.create(
        connection=meter,
        connection_revision=EpiasConnectionRevision.objects.get(connection=meter),
        entry_kind="opening",
        source="migration_seed",
        outcome="unknown",
        observed_at=NOW,
        effective_at=NOW,
        known_at=NOW,
    )
    _cutover()
    _publish_editions(
        (EpiasPlant(8, CODE, "Solar", "Solar"), UNRELATED),
        NOW,
        (EpiasPlant(95, CODE, "Solar", "Solar"),),
    )
    reconcile_market_directory(NOW)
    meter.refresh_from_db()
    assert (meter.revision, meter.provider_plant_id, meter.settlement_plant_id) == (1, 7, None)
    assert evidence.get() == seed


def test_an_enabled_meter_without_its_revision_skips_enrichment_and_restarts_locally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.accounts.authorization import Platform
    from pyracast.metering.code_state import plant_code_state
    from pyracast.metering.operations import reconnect_epias

    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, plant = make_plant(monkeypatch)
    migrate(BEFORE)
    meter = EpiasConnection.objects.create(
        plant=plant, revision=3, provider_plant_id=7, eic=CODE, enabled=True
    )
    _publish_editions((EpiasPlant(7, CODE, "Solar", "Solar"), UNRELATED), NOW)
    _cutover()
    reconcile_market_directory(NOW)
    assert not EpiasMeterEvidence.objects.filter(connection=meter).exists()
    assert reconnect_epias(
        plant.pk,
        access=Platform(system.admin),
        expected_version=plant_code_state(plant).version,
    )
    _publish_editions(
        (EpiasPlant(7, CODE, "Solar", "Solar"), UNRELATED),
        NOW + timedelta(seconds=1),
        (
            EpiasPlant(91, CODE, "Solar A", "A"),
            EpiasPlant(92, CODE, "Solar B", "B"),
        ),
    )
    reconcile_market_directory(NOW + timedelta(seconds=1))
    assert not EpiasMeterEvidence.objects.filter(connection=meter).exists()
    recheck = PlantCodeProposal.objects.open().get(plant=plant)
    assert recheck.manual_error == "epias_plant_identity_mismatch"
    attach(monkeypatch, plant, system.admin, NOW + timedelta(seconds=2), Meter(7))
    revision = EpiasConnectionRevision.objects.get(connection=meter)
    assert (revision.revision, revision.meter_period_start, revision.code_run_start) == (4, 4, 4)
    assert EpiasMeterEvidence.objects.get(connection_revision=revision).entry_kind == "opening"


@pytest.mark.parametrize("invalid", ["foreign", "stale", "origin", "changed_live"])
def test_first_dispatch_clears_unproven_consent_on_the_original_offer(
    monkeypatch: pytest.MonkeyPatch, invalid: str
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    rt, st = _publish_editions((EpiasPlant(7, CODE, "Solar", "Solar"), UNRELATED), NOW)
    system, plant = make_plant(monkeypatch, label="local")
    if invalid == "changed_live":
        original = attach(monkeypatch, plant, system.admin, NOW, Meter(8, code=OTHER_CODE))
    proposal = _confirmed(system, plant, realtime=rt, settlement=st)
    if invalid == "foreign":
        source = _confirmed(*make_plant(monkeypatch, label="foreign"))
        source.retired_at = NOW
        source.resolution = "superseded"
        source.save()
        proposal.restored_from = source
        proposal.accepted_version = ""
    elif invalid == "changed_live":
        EpiasConnection.objects.filter(pk=original.pk).update(name="Renamed")
    elif invalid == "stale":
        proposal.accepted_version = "a" * 64
    else:
        proposal.accepted_origin = "system"
    proposal.save()
    migrate(BEFORE)
    _cutover()
    for _ in range(2):
        _schedule_market(NOW)
        if invalid == "changed_live":
            assert EpiasConnection.objects.get(plant=plant).eic == original.eic
        else:
            assert not EpiasConnection.objects.filter(plant=plant).exists()
        assert PlantCodeProposal.objects.open().get(plant=plant).pk == proposal.pk
        proposal.refresh_from_db()
        assert proposal.accepted_at is None
        assert proposal.accepted_receipt_digest is None
        assert proposal.restored_from_id is None
        assert workspace_code_state(plant).proposal.state == "found"


def test_first_dispatch_only_connects_current_confirmations_including_missing_tails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    live, primary = make_plant(monkeypatch, label="live")
    attach(monkeypatch, primary, live.admin, NOW)
    waiting = _confirmed(*make_plant(monkeypatch, label="waiting"))
    legacy = {}
    for tail in ("missing", "gapped"):
        system, plant = make_plant(monkeypatch, label=f"legacy-{tail}")
        meter = EpiasConnection.objects.create(
            plant=plant,
            revision=3,
            provider_plant_id=7,
            eic=CODE,
            enabled=False,
            disconnect_cause="code_removed",
        )
        legacy[tail] = system, meter, _confirmed(system, plant)
    held: dict[str, PlantCodeProposal] = {}
    extra_entries: list[EpiasPlant] = []
    restrictions: dict[str, dict[str, object]] = {
        "pending": {"outcome": "pending", "requested_at": NOW + timedelta(seconds=1)},
        "ambiguous": {"outcome": "ambiguous"},
        "not_found": {"outcome": "not_found"},
        "unnamed": {"epias_name": " "},
        "manual_error": {
            "manual_error": "epias_plant_identity_mismatch",
            "manual_candidates": [{"directory": "realtime", "id": 7, "name": "Solar"}],
        },
        "manual_only": {"manual_only": True},
        "verified_choice": {"operator_verified": True},
        "stale": {"accepted_version": "0" * 64},
    }
    for reason, flags in restrictions.items():
        system, plant = make_plant(monkeypatch, label=reason)
        code = f"40X{plant.pk:013d}" if reason in ("ambiguous", "not_found") else CODE
        proposal = _confirmed(system, plant, code)
        PlantCodeProposal.objects.filter(pk=proposal.pk).update(**flags)
        if reason == "ambiguous":
            extra_entries.extend(
                (
                    EpiasPlant(700 + plant.pk, code, "Solar A", "A"),
                    EpiasPlant(800 + plant.pk, code, "Solar B", "B"),
                )
            )
        held[reason] = proposal
    for status in ("pending", "suspended", "binned", "verification", "unconfirmed"):
        system, plant = make_plant(monkeypatch, label=f"excluded-{status}")
        proposal = _confirmed(system, plant)
        if status == "verification":
            EicVerification.objects.create(
                lookup=proposal,
                action="connect",
                operator=system.admin,
                expected_eic=CODE,
                provider_plant_id=999,
                requested_at=NOW + timedelta(seconds=1),
            )
        elif status == "unconfirmed":
            proposal.clear_acceptance()
        elif status == "binned":
            trash_region(Member(system.member), system.tenant.pk, plant.region_id)
        else:
            Region.objects.filter(pk=plant.region_id).update(status=status)
    for offset, reason in enumerate(("stopped_by_pyracast", "identity_differs"), start=1):
        system, plant = make_plant(monkeypatch, label=reason)
        code = f"40X{plant.pk:013d}"
        provider_id = 1000 + offset
        EpiasConnection.objects.create(
            plant=plant,
            provider_plant_id=provider_id if reason == "stopped_by_pyracast" else provider_id + 10,
            enabled=False,
            reconnect_required=True,
            disconnect_cause="operator",
            eic=code,
        )
        proposal = _confirmed(system, plant, code, provider_plant_id=provider_id)
        extra_entries.append(EpiasPlant(provider_id, code, "Solar", "Solar"))
        held[reason] = proposal
    late_system, late_plant = make_plant(monkeypatch, label="late")
    late = _confirmed(late_system, late_plant)
    PlantCodeProposal.objects.filter(pk=late.pk).update(epias_name="")
    rt, st = _publish_editions(
        (EpiasPlant(7, CODE, "Solar", "Solar"), UNRELATED, *extra_entries),
        NOW,
    )
    PlantCodeProposal.objects.open().update(realtime_edition=rt, settlement_edition=st)
    migrate(BEFORE)
    EpiasConnectionRevision.objects.create(
        connection=legacy["gapped"][1],
        revision=1,
        meter_period_start=1,
        code_run_start=1,
        provider_plant_id=7,
        eic=CODE,
        connected_at=NOW,
    )
    _cutover()

    for _ in range(2):
        _schedule_market(NOW)
        assert set(
            EpiasConnection.objects.filter(enabled=True).values_list("plant_id", flat=True)
        ) == {primary.pk, waiting.plant_id, *(meter.plant_id for _, meter, _ in legacy.values())}
        for reason, original in [*held.items(), ("unnamed", late)]:
            original.refresh_from_db()
            current = PlantCodeProposal.objects.open().get(plant=original.plant)
            if reason == "unnamed":
                assert original.resolution == "replaced"
                assert current.pk != original.pk
            else:
                assert current.pk == original.pk
            assert current.accepted_at is None
            assert current.retired_at is None
            state = workspace_code_state(original.plant).proposal
            expected = {"pending": "checking", "not_found": "not_found", "stale": "found"}.get(
                reason, "needs_review"
            )
            assert state.state == expected
            if state.state == "needs_review":
                assert state.review_reason == (
                    "verified_choice" if reason == "manual_only" else reason
                )
                assert (
                    PlantCodeProposal.objects.open().needs_review().filter(pk=current.pk).exists()
                )
    for system, meter, proposal in legacy.values():
        meter.refresh_from_db()
        assert meter.revision == 4
        revisions = EpiasConnectionRevision.objects.filter(connection=meter)
        assert revisions.filter(revision=4, meter_period_start=4, code_run_start=4).exists()
        detach(monkeypatch, proposal.plant, system.admin, NOW)
        attach(monkeypatch, proposal.plant, system.admin, NOW, Meter(7))
        assert revisions.filter(revision=5, meter_period_start=4, code_run_start=4).exists()


def _two_revisions(plant: Plant, *, inverted: bool = False) -> EpiasConnection:
    meter = EpiasConnection.objects.create(
        plant=plant, revision=2, provider_plant_id=7, eic=CODE, settlement_plant_id=21, enabled=True
    )
    for number in (1, 2):
        at = NOW.replace(hour=9 + number)
        revision = EpiasConnectionRevision.objects.create(
            connection=meter,
            revision=number,
            meter_period_start=1,
            code_run_start=1,
            provider_plant_id=7,
            eic=CODE,
            connected_at=at,
        )
        EpiasMeterEvidence.objects.create(
            connection=meter,
            connection_revision=revision,
            entry_kind="opening",
            source="activation",
            outcome="established",
            settlement_plant_id=21,
            observed_at=at,
            effective_at=at,
            known_at=NOW.replace(hour=12) if inverted and number == 1 else at,
        )
    return meter


@pytest.mark.parametrize("gap", ["missing_revision", "missing_opening_evidence"])
def test_hold_resolution_requires_current_revision_evidence_on_released_meter(
    monkeypatch: pytest.MonkeyPatch, gap: str
) -> None:
    from html import unescape

    from django.urls import reverse

    from pyracast.accounts.authorization import Platform
    from pyracast.accounts.models import UserLanguagePreference
    from pyracast.errors import DomainError, ErrorCode
    from pyracast.metering.code_state import plant_code_state
    from pyracast.metering.models import MeterEvidenceSource
    from pyracast.metering.operations import (
        VerifiedMeter,
        evidence_head,
        plan_connection_write,
        resolve_settlement_contradiction,
    )
    from pyracast.metering.plant_codes import connect_proposal, propose_code
    from pyracast.orchestration.onboarding import reconcile_production
    from tests.support.api import verified_admin

    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, plant = make_plant(monkeypatch)
    apps = migrate_schema(BEFORE)
    meter = _two_revisions(plant)
    hold = EpiasMeterEvidence.objects.create(
        connection=meter,
        connection_revision=EpiasConnectionRevision.objects.get(connection=meter, revision=2),
        entry_kind="update",
        source="scheduled_settlement",
        outcome="contradicted",
        settlement_plant_id=21,
        settlement_candidates=[{"directory": "settlement", "id": 22, "name": "Solar"}],
        effective_at=NOW,
        observed_at=NOW,
        known_at=NOW,
    )
    if gap == "missing_opening_evidence":
        EpiasConnectionRevision.objects.create(
            connection=meter,
            revision=3,
            meter_period_start=1,
            code_run_start=1,
            provider_plant_id=7,
            eic=CODE,
            connected_at=NOW,
        )
    EpiasConnection.objects.filter(pk=meter.pk).update(
        revision=3, enabled=False, disconnect_cause="code_removed"
    )
    meter.refresh_from_db()
    proposal = historical_create(
        apps,
        PlantCodeProposal,
        plant_id=plant.pk,
        eic=CODE,
        proposed_by_id=system.admin.pk,
        origin="platform",
        proposed_at=NOW,
        requested_at=NOW,
        available_at=NOW,
        manual_only=True,
    )
    EicVerification.objects.create(
        lookup_id=proposal.pk,
        operator=system.admin,
        action="resolve_contradiction",
        expected_eic=CODE,
        connection_revision=3,
        contradiction=hold,
        provider_plant_id=7,
        settlement_plant_id=22,
        requested_at=NOW,
    )
    _cutover()
    _publish_editions(
        (
            EpiasPlant(7, CODE, "Solar", "Solar"),
            EpiasPlant(8, OTHER_CODE, "Replacement", "Replacement"),
            UNRELATED,
        ),
        NOW,
        (
            EpiasPlant(22, CODE, "Solar", "Solar"),
            EpiasPlant(23, OTHER_CODE, "Replacement", "Replacement"),
        ),
    )
    reconcile_market_directory(NOW)
    meter.refresh_from_db()
    assert not meter.enabled
    assert (meter.revision, meter.disconnect_cause, meter.reconnect_required) == (
        3,
        "code_removed",
        False,
    )
    assert not EpiasCollectionJob.objects.filter(connection=meter).exists()
    assert not EicVerification.objects.filter(lookup__plant=plant).exists()
    prior = evidence_head(meter)
    assert prior.hold_id == hold.pk
    client, operator = verified_admin()
    preference = UserLanguagePreference.objects.create(user=operator, language="en")
    url = reverse("admin:workspace_plant", args=(plant.region_id,))
    expected_en = (
        "This plant's connection history is incomplete and may need a repair "
        "before the plant can be reconnected."
    )
    expected_tr = (
        "Bu santralin bağlant\u0131 geçmişi eksik; "
        "santralin yeniden bağlanabilmesi için onar\u0131m gerekebilir."
    )
    for language, expected_text in (("en", expected_en), ("tr", expected_tr)):
        preference.language = language
        preference.save(update_fields=("language",))
        page = client.get(url)
        assert page.status_code == 200
        rendered = unescape(page.content.decode())
        assert expected_text in rendered
        assert "The workspace must reconnect the plant to close this hold." not in rendered
        assert (
            "Bu bekletmeyi kapatmak için çal\u0131şma alan\u0131 santrali yeniden bağlamal\u0131."
            not in rendered
        )
        assert "Verify both identities to resolve." not in rendered
        assert "Çözmek için her iki kimliği doğrulay\u0131n." not in rendered
        assert 'value="epias_resolve_contradiction"' not in rendered
        assert "Verify and close hold" not in rendered
        assert "Doğrula ve bekletmeyi kapat" not in rendered
        posted = client.post(
            url,
            {
                "action": "epias_resolve_contradiction",
                "epias-expected_version": plant_code_state(plant).version,
                "epias-contradiction_id": hold.pk,
                "epias-provider_plant_id": 7,
                "epias-settlement_plant_id": 22,
            },
        )
        assert posted.status_code == 400
        body = unescape(posted.content.decode())
        assert expected_text in body
        assert "This plant has no current technical details." not in body
        assert "Bu santralin geçerli teknik bilgileri yok." not in body
    with pytest.raises(DomainError) as refused:
        plan_connection_write(
            meter,
            VerifiedMeter(CODE, 7, 22, "Solar"),
            prior=prior,
            source=MeterEvidenceSource.CONTRADICTION_RESOLUTION,
            resolves=hold.pk,
        )
    assert refused.value.code == ErrorCode.CONFLICT
    assert refused.value.messages == [expected_en]
    with pytest.raises(DomainError) as blocked:
        resolve_settlement_contradiction(
            plant.pk,
            access=Platform(system.admin),
            expected_version=plant_code_state(plant).version,
            contradiction_id=hold.pk,
            provider_plant_id=7,
            settlement_plant_id=22,
        )
    assert blocked.value.code == ErrorCode.CONFLICT
    assert blocked.value.messages == [expected_en]
    hold_state = plant_code_state(plant).contradiction
    assert hold_state is not None
    assert hold_state.connection_released
    assert not hold_state.resolution_available
    reconnect_code = CODE if gap == "missing_revision" else OTHER_CODE
    expected_settlement = 22 if gap == "missing_revision" else 23
    member = Member(system.member)
    propose_code(
        member,
        system.tenant.pk,
        plant.region_id,
        plant.pk,
        reconnect_code,
        workspace_code_state(plant).version,
    )
    reconcile_market_directory(NOW)
    offer = workspace_code_state(plant)
    assert offer.proposal.state == "found"
    connect_proposal(
        member, system.tenant.pk, plant.region_id, plant.pk, offer.proposal.id, offer.version
    )
    assert reconcile_production() == [offer.proposal.id]
    meter.refresh_from_db()
    assert (meter.enabled, meter.revision, meter.settlement_plant_id) == (
        True,
        4,
        expected_settlement,
    )
    opening = EpiasMeterEvidence.objects.get(resolves=hold)
    assert opening.source == "activation"
    assert (
        opening.connection_revision.meter_period_start,
        opening.connection_revision.code_run_start,
    ) == (4, 4)


def _visible_version(
    connection_payload: Mapping[str, object], proposal_payload: Mapping[str, object]
) -> str:
    import hashlib
    import json

    encoded = json.dumps(
        {"connection": connection_payload, "proposal": proposal_payload},
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


@pytest.mark.parametrize("stage", ["restore", "carry", "revalidate"])
def test_restoration_rejects_pre_cutover_substituted_root_receipt(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    from pyracast.orchestration.onboarding import reconcile_production
    from pyracast.regions.models import AuditAction, AuditEvent
    from pyracast.trash import restore_region

    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system_a, plant_a = make_plant(monkeypatch, label="alpha")
    system_b, plant_b = make_plant(monkeypatch, label="beta")
    attach(monkeypatch, plant_a, system_a.admin, NOW, Meter(8, code=OTHER_CODE))
    apps = migrate_schema(BEFORE)

    rt, st = _publish_editions((EpiasPlant(7, CODE, "Solar", "Solar"), UNRELATED), NOW)
    foreign = historical_create(
        apps,
        PlantCodeProposal,
        plant_id=plant_b.pk,
        eic=CODE,
        outcome="matched",
        epias_name="Solar",
        provider_plant_id=7,
        offer_realtime_id=7,
        offer_registered_name="Solar",
        proposed_by_id=system_b.member.pk,
        proposed_at=NOW,
        origin="workspace",
        requested_at=NOW,
        available_at=NOW,
        looked_up_at=NOW,
        realtime_edition_id=rt.pk,
        settlement_edition_id=st.pk,
    )
    foreign_version = _visible_version(
        {"state": "none"},
        {"id": foreign.pk, "code": CODE, "state": "found", "registered_name": "Solar"},
    )
    historical_model = apps.get_model("metering", "PlantCodeProposal")
    historical_model.objects.filter(pk=foreign.pk).update(
        retired_at=NOW,
        resolution="superseded",
        accepted_by_id=system_b.member.pk,
        accepted_at=NOW,
        accepted_origin="workspace",
        accepted_version=foreign_version,
        accepted_eic=CODE,
        accepted_realtime_id=7,
        accepted_registered_name="Solar",
    )

    superseded = historical_create(
        apps,
        PlantCodeProposal,
        plant_id=plant_a.pk,
        eic=CODE,
        outcome="matched",
        epias_name="Solar",
        provider_plant_id=7,
        offer_realtime_id=7,
        offer_registered_name="Solar",
        proposed_by_id=system_a.member.pk,
        proposed_at=NOW,
        origin="workspace",
        requested_at=NOW,
        available_at=NOW,
        looked_up_at=NOW,
        realtime_edition_id=rt.pk,
        settlement_edition_id=st.pk,
        retired_at=NOW,
        resolution="superseded",
        accepted_by_id=system_b.member.pk,
        accepted_at=NOW,
        accepted_origin="workspace",
        accepted_version=foreign_version,
        accepted_eic=CODE,
        accepted_realtime_id=7,
        accepted_registered_name="Solar",
    )
    EpiasConnection.objects.filter(plant=plant_a).update(
        enabled=False, reconnect_required=True, disconnect_cause="bin"
    )
    Region.objects.filter(pk=plant_a.region_id).update(
        deleted_at=NOW, purge_not_before=NOW + timedelta(days=30)
    )
    AuditEvent.objects.create(
        actor=system_a.member,
        region=plant_a.region,
        action=AuditAction.REGION_TRASHED,
        revision=plant_a.region.revision,
        details={
            "interrupted_proposal_id": superseded.pk,
            "acceptance_source_id": superseded.pk,
        },
    )
    restored_id: int | None = None
    if stage in ("carry", "revalidate"):
        Region.objects.filter(pk=plant_a.region_id).update(deleted_at=None, purge_not_before=None)
        carried_fields: dict[str, object] = (
            {
                "outcome": "matched",
                "epias_name": "Solar",
                "provider_plant_id": 7,
                "offer_realtime_id": 7,
                "offer_registered_name": "Solar",
                "looked_up_at": NOW,
                "realtime_edition_id": rt.pk,
                "settlement_edition_id": st.pk,
                "accepted_by_id": system_b.member.pk,
                "accepted_at": NOW,
                "accepted_origin": "workspace",
                "accepted_version": "",
                "accepted_eic": CODE,
                "accepted_realtime_id": 7,
                "accepted_registered_name": "Solar",
            }
            if stage == "revalidate"
            else {"outcome": "pending"}
        )
        restored_id = historical_create(
            apps,
            PlantCodeProposal,
            plant_id=plant_a.pk,
            eic=CODE,
            proposed_by_id=system_a.member.pk,
            proposed_at=NOW,
            origin="workspace",
            requested_at=NOW,
            available_at=NOW,
            restored_from_id=superseded.pk,
            **carried_fields,
        ).pk

    _cutover()
    if stage == "restore":
        restore_region(Member(system_a.member), system_a.tenant.pk, plant_a.region_id)
        restored = PlantCodeProposal.objects.open().get(plant=plant_a)
    else:
        assert restored_id is not None
        restored = PlantCodeProposal.objects.get(pk=restored_id)
    reconcile_market_directory(NOW)
    assert reconcile_production() == []
    restored.refresh_from_db()
    if stage == "restore":
        assert restored.restored_from_id is None
    assert restored.accepted_at is None
    assert restored.accepted_receipt_digest is None
    assert workspace_code_state(plant_a).proposal.state == "found"
    meter_a = EpiasConnection.objects.get(plant=plant_a)
    assert not meter_a.enabled
    assert meter_a.eic == OTHER_CODE


def test_restoration_preserves_reproducible_legacy_superseded_and_connected_roots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.orchestration.onboarding import reconcile_production
    from pyracast.regions.models import AuditAction, AuditEvent
    from pyracast.trash import restore_region, trash_region

    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system_s, plant_s = make_plant(monkeypatch, label="superseded-legacy")
    system_n, plant_n = make_plant(monkeypatch, label="unconnected-legacy")
    system_c, plant_c = make_plant(monkeypatch, label="connected-legacy")
    meter_s = attach(monkeypatch, plant_s, system_s.admin, NOW, Meter(8, code=OTHER_CODE))
    attach(monkeypatch, plant_c, system_c.admin, NOW, Meter(7, code=CODE))
    apps = migrate_schema(BEFORE)

    rt, st = _publish_editions((EpiasPlant(7, CODE, "Solar plant", "Solar"), UNRELATED), NOW)
    historical_model = apps.get_model("metering", "PlantCodeProposal")
    superseded_ids: dict[int, int] = {}

    for system, plant, connection_payload in (
        (
            system_s,
            plant_s,
            {
                "state": "connected",
                "code": meter_s.eic,
                "registered_name": meter_s.name,
                "revision": meter_s.revision,
            },
        ),
        (system_n, plant_n, {"state": "none"}),
    ):
        superseded = historical_create(
            apps,
            PlantCodeProposal,
            plant_id=plant.pk,
            eic=CODE,
            outcome="matched",
            epias_name="Solar plant",
            provider_plant_id=7,
            offer_realtime_id=7,
            offer_registered_name="Solar plant",
            proposed_by_id=system.member.pk,
            proposed_at=NOW,
            origin="workspace",
            requested_at=NOW,
            available_at=NOW,
            looked_up_at=NOW,
            realtime_edition_id=rt.pk,
            settlement_edition_id=st.pk,
        )
        superseded_ids[plant.pk] = superseded.pk
        legit_version = _visible_version(
            connection_payload,
            {"id": superseded.pk, "code": CODE, "state": "found", "registered_name": "Solar plant"},
        )
        historical_model.objects.filter(pk=superseded.pk).update(
            retired_at=NOW,
            resolution="superseded",
            accepted_by_id=system.member.pk,
            accepted_at=NOW,
            accepted_origin="workspace",
            accepted_version=legit_version,
            accepted_eic=CODE,
            accepted_realtime_id=7,
            accepted_registered_name="Solar plant",
        )
        EpiasConnection.objects.filter(plant=plant).update(
            enabled=False, reconnect_required=True, disconnect_cause="bin"
        )
        Region.objects.filter(pk=plant.region_id).update(
            deleted_at=NOW, purge_not_before=NOW + timedelta(days=30)
        )
        AuditEvent.objects.create(
            actor=system.member,
            region=plant.region,
            action=AuditAction.REGION_TRASHED,
            revision=plant.region.revision,
            details={
                "interrupted_proposal_id": superseded.pk,
                "acceptance_source_id": superseded.pk,
            },
        )

    connected = historical_model.objects.get(plant_id=plant_c.pk, resolution="connected")
    historical_model.objects.filter(pk=connected.pk).update(
        offer_realtime_id=None,
        offer_settlement_id=None,
        offer_registered_name="",
        accepted_by_id=system_c.member.pk,
        accepted_at=NOW,
        accepted_origin="workspace",
        accepted_version="b" * 64,
        accepted_eic="",
        accepted_realtime_id=None,
        accepted_settlement_id=None,
        accepted_registered_name="",
    )
    EpiasConnection.objects.filter(plant=plant_c).update(
        enabled=False, reconnect_required=True, disconnect_cause="bin"
    )
    Region.objects.filter(pk=plant_c.region_id).update(
        deleted_at=NOW, purge_not_before=NOW + timedelta(days=30)
    )
    AuditEvent.objects.create(
        actor=system_c.member,
        region=plant_c.region,
        action=AuditAction.REGION_TRASHED,
        revision=plant_c.region.revision,
        details={
            "interrupted_proposal_id": None,
            "acceptance_source_id": connected.pk,
        },
    )

    _cutover()
    cases = ((system_s, plant_s), (system_n, plant_n), (system_c, plant_c))
    for system, plant in cases:
        restore_region(Member(system.member), system.tenant.pk, plant.region_id)
    reconcile_market_directory(NOW)
    activated = reconcile_production()
    assert len(activated) == 3
    for plant in (plant_s, plant_n, plant_c):
        meter = EpiasConnection.objects.get(plant=plant)
        assert (meter.enabled, meter.eic, meter.provider_plant_id) == (True, CODE, 7)

    for system, plant in cases:
        trash_region(Member(system.member), system.tenant.pk, plant.region_id)
    for proposal in PlantCodeProposal.objects.filter(pk__in=activated):
        assert proposal.accepted_at is not None
        assert proposal.accepted_version == ""
        assert proposal.accepted_receipt_digest is None
    for system, plant in cases:
        restore_region(Member(system.member), system.tenant.pk, plant.region_id)
    reconcile_market_directory(NOW)
    reactivated = reconcile_production()
    assert len(reactivated) == 3
    for plant in (plant_s, plant_n, plant_c):
        meter = EpiasConnection.objects.get(plant=plant)
        assert (meter.enabled, meter.eic, meter.provider_plant_id) == (True, CODE, 7)
    for plant in (plant_s, plant_n):
        root = PlantCodeProposal.objects.get(pk=superseded_ids[plant.pk])
        assert root.accepted_receipt_digest is not None
    assert PlantCodeProposal.objects.get(pk=connected.pk).accepted_receipt_digest is None
    for proposal in PlantCodeProposal.objects.filter(pk__in=reactivated):
        assert proposal.accepted_version == ""
        assert proposal.accepted_receipt_digest is None


@pytest.mark.parametrize("kind", ["update", "opening"])
def test_inverted_knowledge_across_revisions_preserves_the_current_meter(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    _, plant = make_plant(monkeypatch)
    migrate(BEFORE)
    meter = _two_revisions(plant, inverted=True)
    _cutover()

    def write(at: datetime) -> EpiasMeterEvidence:
        with transaction.atomic():
            if kind == "opening":
                EpiasConnection.objects.filter(pk=meter.pk).update(revision=3)
                revision = EpiasConnectionRevision.objects.create(
                    connection=meter,
                    revision=3,
                    meter_period_start=1,
                    code_run_start=1,
                    provider_plant_id=7,
                    eic=CODE,
                    connected_at=at,
                )
            else:
                revision = EpiasConnectionRevision.objects.get(connection=meter, revision=2)
            return EpiasMeterEvidence.objects.create(
                connection=meter,
                connection_revision=revision,
                entry_kind=kind,
                source="activation" if kind == "opening" else "scheduled_settlement",
                outcome="established",
                settlement_plant_id=21,
                observed_at=at,
                effective_at=at,
                known_at=at,
            )

    with pytest.raises(IntegrityError, match="advance in knowledge order"):
        write(NOW.replace(hour=11, minute=30))
    evidence = write(NOW)
    assert evidence.connection_revision.revision == (3 if kind == "opening" else 2)
    assert evidence.connection_revision.meter_period_start == 1
    assert evidence.known_at == NOW


def test_cutover_after_meter_collection_conversion_enforces_guards_and_shares_one_collection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    first, primary = make_plant(monkeypatch, label="primary")
    second, secondary = make_plant(monkeypatch, label="secondary")
    meter = attach(monkeypatch, primary, first.admin, NOW, Meter(7, 17, CODE))
    # Roll back before 0025_meter_collection, then migrate forward to 0026 so the parent
    # cutover converts the existing connection before 0027_independent_connections runs.
    migrate(("metering", "0024_official_publications"))
    migrate(BEFORE)

    feeds = {
        (row.source_kind, row.eic, row.provider_plant_id): row.pk
        for row in MeterCollection.objects.all()
    }
    assert set(feeds) == {
        ("realtime_generation", CODE, 7),
        ("settlement_injection", CODE, 17),
    }
    assert set(
        MeterSubscription.objects.filter(connection=meter, active=True).values_list(
            "source_kind", "collection_id"
        )
    ) == {
        ("realtime_generation", feeds["realtime_generation", CODE, 7]),
        ("settlement_injection", feeds["settlement_injection", CODE, 17]),
    }
    with pytest.raises(IntegrityError) as held, transaction.atomic():
        EpiasConnection.objects.create(
            plant=secondary,
            provider_plant_id=7,
            settlement_plant_id=17,
            eic=CODE,
            enabled=True,
        )
    assert isinstance(held.value.__cause__, psycopg.IntegrityError)
    assert held.value.__cause__.diag.constraint_name == "epiasconnection_held_code_uniq"

    _cutover()

    second_meter = attach(monkeypatch, secondary, second.admin, NOW, Meter(7, 17, CODE))
    assert {
        (row.source_kind, row.eic, row.provider_plant_id): row.pk
        for row in MeterCollection.objects.all()
    } == feeds
    for kind, number in (("realtime_generation", 7), ("settlement_injection", 17)):
        assert set(
            MeterSubscription.objects.filter(
                collection_id=feeds[kind, CODE, number], active=True
            ).values_list("plant_id", "connection_id")
        ) == {(primary.pk, meter.pk), (secondary.pk, second_meter.pk)}

    with pytest.raises(IntegrityError) as mismatch, transaction.atomic():
        EpiasConnectionRevision.objects.create(
            connection=meter,
            revision=2,
            meter_period_start=1,
            code_run_start=1,
            provider_plant_id=7,
            eic=CODE,
            connected_at=NOW + timedelta(minutes=5),
        )
    assert isinstance(mismatch.value.__cause__, psycopg.IntegrityError)
    assert mismatch.value.__cause__.sqlstate == "23514"
    assert (
        mismatch.value.__cause__.diag.message_primary
        == "EPIAS connection revision must match the connection revision"
    )

    def write_missing_opening() -> None:
        with transaction.atomic():
            EpiasConnection.objects.filter(pk=second_meter.pk).update(revision=2)
            EpiasConnectionRevision.objects.create(
                connection=second_meter,
                revision=2,
                meter_period_start=1,
                code_run_start=1,
                provider_plant_id=7,
                eic=CODE,
                connected_at=NOW + timedelta(minutes=5),
            )

    with pytest.raises(IntegrityError) as missing_opening:
        write_missing_opening()
    assert isinstance(missing_opening.value.__cause__, psycopg.IntegrityError)
    assert missing_opening.value.__cause__.sqlstate == "23514"
