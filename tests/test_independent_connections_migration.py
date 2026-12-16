import psycopg
import pytest
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext

from pyracast.accounts.authorization import Member
from pyracast.background.failures import BACK_OFF, ItemsFailedError
from pyracast.metering.code_state import workspace_code_state
from pyracast.metering.models import (
    EicVerification,
    EpiasCollectionJob,
    EpiasConnection,
    EpiasConnectionRevision,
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
from tests.support.meter_periods import CODE, Meter, attach, detach
from tests.support.migrations import forward, migrate
from tests.support.plant_operations import make_plant

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.usefixtures("leaf")]

BEFORE = ("metering", "0018_plant_code_proposal")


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
            PlantCodeProposal,
            EicVerification,
        )
    }


def _cutover() -> None:
    before = _inventory()
    with CaptureQueriesContext(connection) as queries:
        forward()
    assert _inventory() == before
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
            "SELECT tgenabled, provolatile FROM pg_trigger JOIN pg_proc ON tgfoid = pg_proc.oid "
            "WHERE tgname = 'epiasconnectionrevision_meter_period_guard'"
        )
        assert cursor.fetchall() == [("O", "v")]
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
    migrate(BEFORE)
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
    _cutover()
    before = _inventory()
    migrate(BEFORE)
    assert _inventory() == before
    _cutover()


def _confirmed(system: System, plant: Plant, code: str = CODE) -> PlantCodeProposal:
    proposal = PlantCodeProposal.objects.create(
        plant=plant,
        eic=code,
        outcome="matched",
        epias_name="Solar",
        provider_plant_id=7,
        proposed_by=system.member,
        proposed_at=NOW,
        origin="workspace",
        available_at=NOW,
        looked_up_at=NOW,
    )
    proposal.accepted_version = workspace_code_state(plant).version
    proposal.accepted_by = system.member
    proposal.accepted_origin = "workspace"
    proposal.accepted_at = NOW
    proposal.save()
    return proposal


def test_zero_and_duplicate_revisions_are_refused_before_and_after_cutover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migrate(BEFORE)
    system, plant = make_plant(monkeypatch)
    meter = attach(monkeypatch, plant, system.admin, NOW)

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
    migrate(BEFORE)
    system, plant = make_plant(monkeypatch, label="ahead")
    meter = EpiasConnection.objects.create(
        plant=plant,
        revision=2,
        provider_plant_id=7,
        eic=CODE,
        enabled=False,
        disconnect_cause="code_removed",
    )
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
    proposal = _confirmed(system, plant)
    waiting = _confirmed(*make_plant(monkeypatch, label="waiting"))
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


def test_first_dispatch_only_connects_current_confirmations_including_missing_tails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migrate(BEFORE)
    live, primary = make_plant(monkeypatch, label="live")
    attach(monkeypatch, primary, live.admin, NOW)
    waiting = _confirmed(*make_plant(monkeypatch, label="waiting"))
    legacy = []
    for tail in (False, True):
        system, plant = make_plant(monkeypatch, label=f"legacy-{tail}")
        meter = EpiasConnection.objects.create(
            plant=plant,
            revision=3,
            provider_plant_id=7,
            eic=CODE,
            enabled=False,
            disconnect_cause="code_removed",
        )
        if tail:
            EpiasConnectionRevision.objects.create(
                connection=meter,
                revision=1,
                meter_period_start=1,
                code_run_start=1,
                provider_plant_id=7,
                eic=CODE,
                connected_at=NOW,
            )
        legacy.append((system, meter, _confirmed(system, plant)))
    held = {}
    restrictions: dict[str, dict[str, object]] = {
        "pending": {"outcome": "pending"},
        "failed": {"outcome": "failed"},
        "ambiguous": {"outcome": "ambiguous"},
        "not_found": {"outcome": "not_found"},
        "unnamed": {"epias_name": " "},
        "manual_error": {"manual_error": "epias_plant_identity_mismatch"},
        "manual_only": {"manual_only": True},
        "verified_choice": {"operator_verified": True},
        "stale": {"accepted_version": "0" * 64},
    }
    for reason, flags in restrictions.items():
        proposal = _confirmed(*make_plant(monkeypatch, label=reason))
        PlantCodeProposal.objects.filter(pk=proposal.pk).update(**flags)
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
                provider_plant_id=7,
                available_at=NOW,
            )
        elif status == "unconfirmed":
            proposal.clear_acceptance()
        elif status == "binned":
            trash_region(Member(system.member), system.tenant.pk, plant.region_id)
        else:
            Region.objects.filter(pk=plant.region_id).update(status=status)
    for reason in ("stopped_by_pyracast", "identity_differs"):
        system, plant = make_plant(monkeypatch, label=reason)
        code = f"40X{plant.pk:013d}"
        EpiasConnection.objects.create(
            plant=plant,
            provider_plant_id=7 if reason == "stopped_by_pyracast" else 8,
            enabled=False,
            reconnect_required=True,
            disconnect_cause="operator",
            eic=code,
        )
        held[reason] = _confirmed(system, plant, code)
    late = _confirmed(*make_plant(monkeypatch, label="late"))
    PlantCodeProposal.objects.filter(pk=late.pk).update(epias_name="")
    before = _inventory()
    forward()
    assert _inventory() == before

    for _ in range(2):
        _schedule_market(NOW)
        assert set(
            EpiasConnection.objects.filter(enabled=True).values_list("plant_id", flat=True)
        ) == {primary.pk, waiting.plant_id, *(meter.plant_id for _, meter, _ in legacy)}
        for reason, proposal in [*held.items(), ("unnamed", late)]:
            proposal.refresh_from_db()
            assert proposal.accepted_at is None
            assert proposal.retired_at is None
            state = workspace_code_state(proposal.plant).proposal
            expected = {"pending": "checking", "not_found": "not_found", "stale": "found"}.get(
                reason, "needs_review"
            )
            assert state.state == expected
            if state.state == "needs_review":
                assert state.review_reason == (
                    "verified_choice" if reason == "manual_only" else reason
                )
                assert (
                    PlantCodeProposal.objects.open().needs_review().filter(pk=proposal.pk).exists()
                )
    for system, meter, proposal in legacy:
        meter.refresh_from_db()
        assert meter.revision == 4
        revisions = EpiasConnectionRevision.objects.filter(connection=meter)
        assert revisions.filter(revision=4, meter_period_start=4, code_run_start=4).exists()
        detach(monkeypatch, proposal.plant, system.admin, NOW)
        attach(monkeypatch, proposal.plant, system.admin, NOW, Meter(7))
        assert revisions.filter(revision=5, meter_period_start=4, code_run_start=4).exists()
