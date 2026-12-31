from collections import Counter
from collections.abc import Iterator
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.apps import apps
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import User
from django.db import IntegrityError, OperationalError, connection, transaction
from django.db.models import Model

from pyracast.background.clock import Clock
from pyracast.background.deadlines import LEASE
from pyracast.epias import (
    SCHEDULE_ORG_BATCH,
    EpiasCall,
    EpiasClient,
    EpiasError,
    EpiasScheduleUnit,
    OfficialKgupDay,
    PlanPage,
    kgup_day_bounds,
)
from pyracast.errors import ConflictError, ForbiddenError
from pyracast.metering.market_admission import reserve
from pyracast.metering.market_controls import (
    recheck_official_incident,
    reopen_official_resource,
    stop_official_resource,
)
from pyracast.metering.market_priority import PUBLICATION
from pyracast.metering.models import (
    MarketAccount,
    OfficialAttempt,
    OfficialEdition,
    OfficialIncident,
    OfficialInput,
    OfficialReceipt,
    OfficialRequest,
    OfficialResource,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
    OfficialSubscription,
)
from pyracast.metering.official_acquisition import Scope, demand, recover_expired
from pyracast.metering.official_publication_runtime import (
    run_official_publication,
    seed_official_requests,
)
from pyracast.metering.official_publications import OfficialPublications
from pyracast.metering.official_schedule_publication import OfficialScheduleUnitInput
from pyracast.metering.official_schedule_runtime import run_official_schedule_job
from pyracast.metering.official_schedule_scheduler import (
    DAY,
    enqueue_official_schedule_jobs,
    request_official_schedule_recheck,
    retry_missed_official_schedules,
)
from pyracast.metering.official_schedules import (
    configure_official_schedule,
    discover_official_schedule_mapping,
    official_schedule_hours,
    revoke_official_schedule,
)
from pyracast.metering.official_subscriptions import subscribe
from pyracast.orchestration.delivery_health import DISPATCH_LAG, Window, delivery_health
from pyracast.orchestration.fault_observation import observation
from pyracast.orchestration.standing_faults import State
from pyracast.plants.models import Plant
from pyracast.plants.past_start import record_first_day
from pyracast.platform_admin.official_schedule_catalog import ScheduleCatalogForm
from pyracast.platform_admin.operations_page import operations_context
from tests.support.concurrency import (
    behind_open_transaction,
    row_locked_elsewhere,
    short_lock_timeout,
)
from tests.support.customer_ranks import only_pyracast_looks
from tests.support.delivery_health import alarm_count, health_count
from tests.support.domain import NOW, System
from tests.support.job_states import supersede_official_schedule_job
from tests.support.metering import connect
from tests.support.official_schedule_jobs import MOVED_UNIT, TODAY, UNIT, JobProvider, refused
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)
HOUR = timedelta(hours=1)


class WorkerLost(BaseException):
    """Ends a run where a stopped process would, past every handler of errors."""


class Publications(JobProvider):
    def __init__(self) -> None:
        super().__init__()
        self.known_units = (UNIT, MOVED_UNIT)
        self._page_size = 100
        self.sent: list[int] = []
        self.failure = ""
        self.values = {UNIT.uevcb_id: 4, MOVED_UNIT.uevcb_id: 6}

    def first_kgup(
        self,
        organization_id: int,
        uevcb_id: int,
        target_date: date,
        *,
        deadline: float | None = None,
    ) -> OfficialKgupDay:
        answer = EpiasClient.first_kgup(
            self, organization_id, uevcb_id, target_date, deadline=deadline
        )
        return replace(answer, retrieved_at=self.retrieved_at)

    def _data(
        self,
        endpoint: str,
        body: dict[str, Any] | None = None,
        deadline: float | None = None,
        *,
        call: EpiasCall,
        base: str = "",
        evidence: list[Any] | None = None,
    ) -> dict[str, object]:
        assert body
        assert call == EpiasCall.PLAN
        assert not connection.in_atomic_block
        unit = body["uevcbId"]
        self.sent.append(unit)
        failure = self.failure if unit == MOVED_UNIT.uevcb_id else ""
        if failure == "503":
            raise refused("plan", 503)
        if failure == "timeout":
            raise EpiasError("epias_request_failed", call=call, transport="timeout")
        if failure == "schema":
            return {"items": None}
        if failure == "unforeseen":
            raise KeyError("toplam")
        if failure == "database":
            raise OperationalError("the connection was lost")
        if failure == "lost_worker":
            raise WorkerLost
        count = {"partial": 23, "missing": 0}.get(failure, 24)
        page = body["page"]
        start = (page["number"] - 1) * page["size"]
        value = self.values[unit]
        return {
            "page": {**page, "total": count},
            "items": [
                {
                    "date": body["startDate"],
                    "time": f"{hour:02}:00",
                    "toplam": value,
                    "gunes": value,
                }
                for hour in range(start, min(start + page["size"], count))
            ],
        }


def _job(
    monkeypatch: pytest.MonkeyPatch, *units: int, starts_on: date = TODAY
) -> tuple[System, Plant, Publications, OfficialScheduleJob]:
    system, plant = make_plant(monkeypatch)
    provider = Publications()
    monkeypatch.setattr("pyracast.metering.official_schedules.get_epias_client", lambda: provider)
    mapping = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=starts_on,
        ends_before=None,
        units=[provider.known_units[i] for i in units],
    )
    enqueue_official_schedule_jobs(NOW)
    job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=TODAY)
    return system, plant, provider, job


def test_single_workspace_catalogues_coalesce_and_reuse_across_console_and_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    meter = connect(plant, system.admin)
    provider = JobProvider()
    monkeypatch.setattr("pyracast.metering.official_schedules.get_epias_client", lambda: provider)
    mapping = discover_official_schedule_mapping(meter.pk, meter.revision, now=NOW)
    assert mapping is not None
    enqueue_official_schedule_jobs(NOW)
    job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=TODAY)
    assert run_official_schedule_job(job.pk, now=NOW)
    for selector in ("", UNIT.uevcb_eic):
        form = ScheduleCatalogForm(
            {"effective_date": TODAY, "organization_id": 31, "unit": selector}
        )
        assert len(form.lookup(actor=system.admin, client=provider).units) == 1
    configure_official_schedule(
        plant.pk, actor=system.admin, starts_on=TODAY, ends_before=None, units=(UNIT,)
    )
    assert Counter(provider.calls) == Counter(
        (call, TODAY)
        for call in (
            "units_by_org",
            "plant_list",
            "units_by_plant",
            "organization_list",
            "unit_check",
            "plan",
        )
    )


@pytest.mark.parametrize("failure", ["503", "timeout", "partial", "schema", "missing"])
def test_missing_or_failing_unit_v_commits_unit_u_and_retry_fetches_only_v(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    _, _, provider, job = _job(monkeypatch, 0, 1)
    provider.failure = failure
    assert not run_official_schedule_job(job.pk, now=NOW)
    assert not OfficialScheduleSnapshot.objects.exists()
    job.refresh_from_db()
    assert job.status == "pending"
    provider.failure = ""
    collected = run_official_schedule_job(job.pk, now=job.available_at + HOUR)
    assert provider.sent == [841, 999, 999]
    assert collected
    job.refresh_from_db()
    assert (job.status, job.last_error) == ("succeeded", "")
    receipt = job.mapping.receipts.get()
    assert (receipt.completeness, receipt.outcome, receipt.proof_kind, receipt.snapshot_id) == (
        "complete",
        "withheld",
        "unproven",
        None,
    )
    assert receipt.inputs.count() == 2
    assert not OfficialScheduleSnapshot.objects.exists()
    assert apps.get_model("metering", "OfficialEdition").objects.filter(product="plan").count() == 2


@pytest.mark.parametrize("mode", ["pages", "increase", "decrease"])
def test_multipage_and_multiunit_coherence_proof_and_unsupported_withholding(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    from pyracast.metering.models import EpiasJobError
    from pyracast.metering.official_schedule_scheduler import (
        missed_schedule_jobs,
        queue_official_schedule_backfill,
    )
    from pyracast.orchestration.waiting_steps import waiting_steps

    assert "coherence_unproven" not in set(EpiasJobError.values)
    single = mode == "pages"
    system, plant, provider, job = _job(monkeypatch, *((0,) if single else (0, 1)))
    if single:
        provider._page_size = 12
    else:
        provider.values[841] += 2 if mode == "increase" else -2
    assert run_official_schedule_job(job.pk, now=NOW)
    assert not OfficialScheduleSnapshot.objects.exists()
    job.refresh_from_db()
    assert (job.status, job.last_error) == ("succeeded", "")
    receipt = job.mapping.receipts.get()
    assert (receipt.completeness, receipt.outcome, receipt.proof_kind, receipt.snapshot_id) == (
        "complete",
        "withheld",
        "unproven",
        None,
    )
    assert receipt.inputs.count() == (1 if single else 2)
    assert health_count("official_schedule_incidents", NOW) == 0
    assert not missed_schedule_jobs(plant.pk, TODAY).exists()
    assert queue_official_schedule_backfill(system.admin, plant.pk, TODAY, TODAY, now=NOW) == 0
    assert waiting_steps(NOW) == {}


def test_equal_recheck_reuses_edition_while_correction_reversion_and_conflict_behave_distinctly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, provider, job = _job(monkeypatch, 0)
    for index, value in enumerate((4, 4, 6, 4)):
        at = NOW + index * 2 * HOUR
        if index:
            assert request_official_schedule_recheck(system.admin, plant.pk, TODAY, now=at)
        provider.values[841] = value
        provider.retrieved_at = at
        assert run_official_schedule_job(job.pk, now=at)
    assert provider.sent == [841] * 4
    editions = (
        apps.get_model("metering", "OfficialEdition")
        .objects.filter(product="plan")
        .order_by("edition_number")
    )
    assert list(editions.values_list("edition_number", flat=True)) == [1, 2, 3]
    assert editions[0].content_sha256 == editions[2].content_sha256 != editions[1].content_sha256
    assert (
        apps.get_model("metering", "OfficialReceipt").objects.filter(edition__in=editions).count()
        == 4
    )


def _check_again(provider: Publications, at: datetime, value: int) -> bool:
    """Another workspace's recheck of the same unit and day."""
    resource = OfficialResource.objects.get()
    unit = next(unit for unit in (UNIT, MOVED_UNIT) if unit.uevcb_eic == resource.uevcb_eic)
    provider.values[unit.uevcb_id] = value
    provider.retrieved_at = at
    check = demand(Scope.plan(resource, TODAY), at, "recheck", refresh=True)
    return run_official_publication(check.pk, client=provider, now=at)


def _planned(plant: Plant) -> set[Decimal | None]:
    return {row.planned_mwh for row in official_schedule_hours(plant, *kgup_day_bounds(TODAY))}


@pytest.mark.parametrize("stored", [4, 6])
def test_a_stored_plan_day_adopts_a_newer_shared_edition_without_another_call(
    monkeypatch: pytest.MonkeyPatch, stored: int
) -> None:
    _, plant, provider, job = _job(monkeypatch, 0)
    provider.values[841] = stored
    assert run_official_schedule_job(job.pk, now=NOW)
    assert _check_again(provider, NOW + 2 * HOUR, 9)
    assert _check_again(provider, NOW + 4 * HOUR, 6)
    sent = list(provider.sent)

    later = NOW + 5 * HOUR
    enqueue_official_schedule_jobs(later)
    assert run_official_schedule_job(job.pk, now=later)
    enqueue_official_schedule_jobs(later)

    job.refresh_from_db()
    assert job.status == "succeeded"
    assert provider.sent == sent
    assert _planned(plant) == {Decimal(6)}


def test_a_stored_plan_day_keeps_its_plan_until_a_failed_shared_check_is_resolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant, provider, job = _job(monkeypatch, 1)
    assert run_official_schedule_job(job.pk, now=NOW)
    assert _check_again(provider, NOW + HOUR, 9)
    provider.failure = "schema"
    assert not _check_again(provider, NOW + 2 * HOUR, 9)
    sent = list(provider.sent)

    enqueue_official_schedule_jobs(NOW + 3 * HOUR)

    job.refresh_from_db()
    assert (job.status, provider.sent) == ("succeeded", sent)
    assert _planned(plant) == {Decimal(6)}
    provider.failure = ""
    assert _check_again(provider, NOW + 4 * HOUR, 9)
    enqueue_official_schedule_jobs(NOW + 5 * HOUR)
    assert run_official_schedule_job(job.pk, now=NOW + 5 * HOUR)
    assert _planned(plant) == {Decimal(9)}


def test_an_older_receipt_without_editions_does_not_hide_a_newer_edition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, provider, job = _job(monkeypatch, 0)
    assert run_official_schedule_job(job.pk, now=NOW)
    OfficialInput.objects.all().delete()
    provider.retrieved_at = NOW + HOUR
    assert request_official_schedule_recheck(system.admin, plant.pk, TODAY, now=NOW + HOUR)
    assert run_official_schedule_job(job.pk, now=NOW + HOUR)
    assert _check_again(provider, NOW + 2 * HOUR, 9)

    enqueue_official_schedule_jobs(NOW + 3 * HOUR)

    assert run_official_schedule_job(job.pk, now=NOW + 3 * HOUR)
    assert _planned(plant) == {Decimal(9)}


def test_a_newer_edition_leaves_a_day_its_mapping_no_longer_covers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, provider, job = _job(monkeypatch, 0, starts_on=TODAY - DAY)
    assert run_official_schedule_job(job.pk, now=NOW)
    assert _check_again(provider, NOW + HOUR, 9)
    OfficialScheduleMapping.objects.filter(pk=job.mapping_id).update(ends_before=TODAY)

    enqueue_official_schedule_jobs(NOW + 2 * HOUR)

    job.refresh_from_db()
    assert job.status == "succeeded"


def test_restoring_automatic_mapping_picks_up_a_held_edition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.support.official_schedule import automatic_mapping

    system, plant = make_plant(monkeypatch)
    provider = Publications()
    monkeypatch.setattr("pyracast.metering.official_schedules.get_epias_client", lambda: provider)
    mapping = automatic_mapping(system, plant, TODAY, NOW, unit=UNIT)
    enqueue_official_schedule_jobs(NOW)
    job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=TODAY)
    assert run_official_schedule_job(job.pk, now=NOW)
    override = configure_official_schedule(
        plant.pk, actor=system.admin, starts_on=TODAY, ends_before=None, units=(UNIT,)
    )
    enqueue_official_schedule_jobs(NOW)
    manual_job = OfficialScheduleJob.objects.get(mapping=override, target_date=TODAY)
    assert run_official_schedule_job(manual_job.pk, now=NOW)
    assert _check_again(provider, NOW + HOUR, 9)
    enqueue_official_schedule_jobs(NOW + 2 * HOUR)
    job.refresh_from_db()
    assert job.status == "succeeded"
    sent = list(provider.sent)
    assert revoke_official_schedule(override.pk, actor=system.admin)
    later = NOW + 5 * HOUR
    enqueue_official_schedule_jobs(later)
    job.refresh_from_db()
    assert job.status == "pending"
    assert run_official_schedule_job(job.pk, now=later)
    assert provider.sent == sent
    assert _planned(job.mapping.plant) == {Decimal(9)}


def test_private_capacity_refusal_alarms_only_that_plant_and_clears_on_projection_or_config_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.official_schedule_status import schedule_collection

    system, plant, provider, job = _job(monkeypatch, 0)
    provider.values[841] = 2000
    assert not run_official_schedule_job(job.pk, now=NOW)
    assert health_count("market_response_changed", NOW + HOUR) == 0
    assert retry_missed_official_schedules(system.admin, plant.pk, now=NOW + 2 * DAY) == 1
    report = delivery_health(NOW + 2 * DAY)
    assert report.alarms["official_schedule_capacity_refused"] == 1
    assert report.counts["official_schedule_incidents"] == 0
    assert schedule_collection(plant, TODAY + 2 * DAY, None).refusal == "capacity_refused"
    provider.values[841] = 4
    enqueue_official_schedule_jobs(NOW + 2 * DAY)
    later = OfficialScheduleJob.objects.get(target_date=TODAY + 2 * DAY)
    assert run_official_schedule_job(later.pk, now=NOW + 2 * DAY)
    assert health_count("official_schedule_capacity_refused", NOW + 2 * DAY + HOUR) == 0
    assert schedule_collection(plant, TODAY + 2 * DAY, None).refusal == ""


def _mailed(key: str, now: datetime) -> bool:
    window = Window(now, DISPATCH_LAG)
    seen = observation(delivery_health(now, window=window), window)
    return key in seen.told_ended and State(key) in seen.states


def test_incident_durability_gap_separation_credential_recovery_and_check_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, provider, job = _job(monkeypatch, 1)
    provider.failure = "schema"
    assert not run_official_schedule_job(job.pk, now=NOW)
    assert alarm_count("official_schedule_incidents", NOW + 2 * DAY) == 1
    assert health_count("market_response_changed", NOW + 2 * DAY) == 0
    assert _mailed("official_schedule_incidents", NOW + 2 * DAY)


def test_stop_reopen_suspend_rereview_and_stopped_incident_alarm_partition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, provider, job = _job(monkeypatch, 1)
    provider.failure = "schema"
    assert not run_official_schedule_job(job.pk, now=NOW)
    report = delivery_health(NOW + HOUR)
    assert report.counts.get("stopped_official_schedule_incidents") == 0
    assert report.alarms["official_schedule_incidents"] == 1


def test_concurrent_coalescing_stop_vs_subscriber_race_and_lock_order_under_postgresql(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, provider, job = _job(monkeypatch, 0)
    observed: list[bool] = []
    send = provider._data

    def acknowledge(*args: Any, **kwargs: Any) -> dict[str, object]:
        with connection.cursor() as cursor:
            cursor.execute("SELECT to_regclass('metering_officialattempt') IS NOT NULL")
            if cursor.fetchone() == (True,):
                cursor.execute(
                    "SELECT count(*) FROM metering_officialattempt WHERE status='started'"
                )
                observed.append(cursor.fetchone() == (1,))
        return send(*args, **kwargs)

    monkeypatch.setattr(provider, "_data", acknowledge)
    assert run_official_schedule_job(job.pk, now=NOW)
    assert observed == [True]


@pytest.mark.parametrize("split", ["pages", "units"])
@pytest.mark.parametrize("shift", [-2, 2])
def test_only_a_common_revision_can_authorize_the_total_across_a_cutoff(
    monkeypatch: pytest.MonkeyPatch, split: str, shift: int
) -> None:
    system, plant, provider, job = _job(monkeypatch, *((0,) if split == "pages" else (0, 1)))
    provider._page_size = 12 if split == "pages" else 100
    pages = provider._plan_pages
    shared = False

    def revisions(
        body: dict[str, object], expected: int, deadline: float | None
    ) -> Iterator[PlanPage]:
        for i, page in enumerate(pages(body, expected, deadline)):
            first = i == 0 and body["uevcbId"] == 841
            yield replace(page, revision="final" if shared else "v1" if first else "v2")

    monkeypatch.setattr(provider, "_plan_pages", revisions)
    provider.values[841] += shift
    collected = run_official_schedule_job(job.pk, now=NOW)
    assert collected == (split == "units")
    assert not OfficialScheduleSnapshot.objects.exists()
    shared = True
    provider.values[999] -= shift
    later = NOW + 2 * HOUR
    provider.retrieved_at = later
    monkeypatch.setattr("django.utils.timezone.now", lambda: later)
    if split == "units":
        withheld = job.mapping.receipts.get()
        assert (withheld.outcome, withheld.proof_kind, withheld.inputs.count()) == (
            "withheld",
            "unproven",
            2,
        )
        assert request_official_schedule_recheck(system.admin, plant.pk, TODAY, now=later)
    else:
        assert OfficialIncident.objects.get().last_error == "epias_page_revision_mismatch"
        job.refresh_from_db()
        assert job.automatic_returns == 1
    assert run_official_schedule_job(job.pk, now=later)
    snapshot = OfficialScheduleSnapshot.objects.get()
    start, end = kgup_day_bounds(TODAY)
    assert not official_schedule_hours(plant, start, end, known_by=later - HOUR)
    assert {
        row.planned_mwh
        for row in official_schedule_hours(plant, start, end, known_by=snapshot.retrieved_at)
    } == {Decimal(4 + shift if split == "pages" else 10)}
    receipt = snapshot.receipts.get()
    assert receipt.inputs.count() == (1 if split == "pages" else 2)
    assert {link.edition.provider_revision_token for link in receipt.inputs.all()} == {"final"}
    assert sum(link.edition.page_count for link in receipt.inputs.all()) == 2


def test_a_contradictory_revision_is_quarantined_until_new_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, provider, job = _job(monkeypatch, 0)
    read = provider.first_kgup
    revision = "original"

    def versioned(*args: Any, **kwargs: Any) -> OfficialKgupDay:
        return replace(read(*args, **kwargs), provider_revision_token=revision)

    monkeypatch.setattr(provider, "first_kgup", versioned)
    assert run_official_schedule_job(job.pk, now=NOW)
    provider.values[841] = 9
    later = NOW + 2 * HOUR
    provider.retrieved_at = later
    assert request_official_schedule_recheck(system.admin, plant.pk, TODAY, now=later)
    assert not run_official_schedule_job(job.pk, now=later)
    incident = OfficialIncident.objects.get()
    assert incident.kind == "revision_conflict"
    assert incident.last_attempt.quarantine_payload is not None
    assert incident.last_attempt.quarantine_payload["items"][0][1] == "9.000000"
    assert OfficialEdition.objects.filter(product="plan").count() == 1
    assert OfficialScheduleSnapshot.objects.count() == 1
    with pytest.raises(IntegrityError), transaction.atomic():
        OfficialEdition.objects.update(content_sha256="1" * 64)
    with pytest.raises(IntegrityError), transaction.atomic():
        OfficialReceipt.objects.update(observed_at=NOW)
    with pytest.raises(IntegrityError), transaction.atomic():
        OfficialIncident.objects.all().delete()
    revision = "new"
    assert recheck_official_incident(incident.pk, actor=system.admin, now=later)
    assert not recheck_official_incident(incident.pk, actor=system.admin, now=later)
    retry = OfficialRequest.objects.get(status="pending", product="plan")
    assert run_official_publication(retry.pk, now=later, client=provider)
    incident.refresh_from_db()
    assert incident.status == "resolved"
    assert incident.resolved_by_edition
    assert incident.resolved_by_edition.provider_revision_token == revision
    assert OfficialScheduleSnapshot.objects.count() == 1


def test_only_the_shared_catalogue_alarms_while_nobody_sees_the_plant_of_a_faulty_unit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = "official_schedule_incidents"
    system, _, provider, job = _job(monkeypatch, 1)
    provider.failure = "schema"
    assert not run_official_schedule_job(job.pk, now=NOW)
    assert delivery_health(NOW).alarms[key] == 1

    only_pyracast_looks(system)
    report = delivery_health(NOW)
    assert key not in report.alarms
    assert report.silent_counts[key] == 1

    unit = OfficialIncident.objects.get()
    catalogue = OfficialIncident.objects.create(
        product="plant_list",
        target_date=TODAY,
        scope_key="c" * 64,
        kind=unit.kind,
        opened_at=unit.last_seen_at - HOUR,
        last_seen_at=unit.last_seen_at - HOUR,
        first_attempt=unit.first_attempt,
        last_attempt=unit.last_attempt,
        last_error=unit.last_error,
    )
    assert delivery_health(NOW).alarms[key] == 1
    assert list(operations_context(key)["official_incidents"]) == [catalogue, unit]


def test_stop_partitions_only_the_affected_incident_and_a_return_reopens_collection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, provider, job = _job(monkeypatch, 1)
    provider.failure = "schema"
    assert not run_official_schedule_job(job.pk, now=NOW)
    resource = OfficialResource.objects.get()
    incident = OfficialIncident.objects.get()

    def stop() -> OfficialResource:
        return stop_official_resource(
            resource.pk,
            actor=system.admin,
            expected_revision=resource.revision,
            reason="Disconnected",
        )

    with pytest.raises(ConflictError):
        stop()
    with pytest.raises(ForbiddenError):
        stop_official_resource(
            resource.pk, actor=system.member, expected_revision=resource.revision, reason="No"
        )
    assert alarm_count("official_schedule_incidents", NOW) == 1
    assert revoke_official_schedule(job.mapping_id, actor=system.admin)
    resource = stop()
    with pytest.raises(ConflictError):
        stop()
    assert LogEntry.objects.filter(change_message__contains="Disconnected").exists()
    seed_official_requests(NOW + 2 * DAY)
    assert not OfficialRequest.objects.filter(target_date=TODAY + 2 * DAY).exists()
    report = delivery_health(NOW + 2 * DAY)
    assert report.counts["official_schedule_incidents"] == 0
    assert report.counts["stopped_official_schedule_incidents"] == 1
    assert not report.alarms.get("stopped_official_schedule_incidents")
    resource = reopen_official_resource(
        resource.pk, actor=system.admin, expected_revision=resource.revision, reason="Resume"
    )
    assert alarm_count("official_schedule_incidents", NOW + 2 * DAY) == 1
    assert health_count("stopped_official_schedule_incidents", NOW + 2 * DAY) == 0
    resource = stop()
    configure_official_schedule(
        job.mapping.plant_id,
        actor=system.admin,
        starts_on=TODAY,
        ends_before=None,
        units=(MOVED_UNIT,),
        client=provider,
    )
    resource.refresh_from_db()
    assert (resource.state, resource.reopen_origin) == ("active", "subscriber")
    assert alarm_count("official_schedule_incidents", NOW) == 1
    provider.failure = ""
    at = NOW + 2 * DAY
    assert recheck_official_incident(incident.pk, actor=system.admin, now=at)
    check = OfficialRequest.objects.get(resource=resource, status="pending")
    assert run_official_publication(check.pk, client=provider, now=at)
    assert health_count("official_schedule_incidents", at) == 0


def test_a_concurrent_subscription_wins_the_stop_race_at_the_parent_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, _, job = _job(monkeypatch, 0)
    resource = OfficialResource.objects.get()
    OfficialSubscription.objects.update(active=False, deactivated_at=NOW)

    def stop() -> None:
        with pytest.raises(ConflictError):
            stop_official_resource(
                resource.pk, actor=system.admin, expected_revision=resource.revision, reason="Pause"
            )

    behind_open_transaction(lambda: subscribe(job.mapping), stop, expect_waiter="blocks")
    assert OfficialSubscription.objects.get().active
    assert OfficialResource.objects.get().state == "active"


def test_a_lost_account_lease_makes_the_attempt_uncertain_before_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, provider, job = _job(monkeypatch, 0)
    send = provider._data

    def lost(*args: Any, **kwargs: Any) -> dict[str, object]:
        result = send(*args, **kwargs)
        MarketAccount.objects.update(lease_expires_at=NOW)
        return result

    monkeypatch.setattr(provider, "_data", lost)
    assert not run_official_schedule_job(job.pk, now=NOW)
    assert not OfficialEdition.objects.filter(product="plan").exists()
    assert OfficialAttempt.objects.filter(status="started").count() == 1
    seed_official_requests(NOW + HOUR)
    assert OfficialAttempt.objects.filter(status="uncertain").count() == 1
    monkeypatch.setattr(provider, "_data", send)
    assert run_official_schedule_job(job.pk, now=NOW + HOUR)
    assert provider.sent == [841, 841]
    assert OfficialInput.objects.count() == 1


@pytest.mark.parametrize("state", ["pending", "suspended"])
def test_review_or_suspension_never_releases_the_subscription(
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    from pyracast.regions.models import Region

    system, _, provider, job = _job(monkeypatch, 0)
    region = Region.objects.filter(pk=system.region.pk)
    region.update(status=state)
    resource = OfficialResource.objects.get()
    with pytest.raises(ConflictError):
        stop_official_resource(resource.pk, actor=system.admin, expected_revision=1, reason="Check")
    region.update(status="approved")
    enqueue_official_schedule_jobs(NOW)
    assert run_official_schedule_job(job.pk, now=NOW)
    assert provider.sent == [841]


@pytest.mark.parametrize("failure", ["partial", "missing", "503", "credentials"])
def test_bounded_public_collection_distinguishes_gaps_outages_and_credential_recovery(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from pyracast.epias import CREDENTIALS_REJECTED, EpiasCredentialsError

    system, _, provider, job = _job(monkeypatch, 1)
    assert revoke_official_schedule(job.mapping_id, actor=system.admin)
    provider.failure = failure
    if failure == "credentials":
        provider.error = EpiasCredentialsError(CREDENTIALS_REJECTED)
        monkeypatch.setattr(provider, "first_kgup", JobProvider.first_kgup.__get__(provider))
    row = OfficialRequest.objects.get(product="plan")
    at = NOW + 2 * DAY
    for _ in range(8):
        assert not run_official_publication(row.pk, client=provider, now=at)
        row.refresh_from_db()
        if failure == "credentials":
            assert not row.attempts
            assert MarketAccount.objects.get().provider_pause_until
            assert not OfficialIncident.objects.exists()
            provider.error = None
            assert run_official_publication(row.pk, client=provider, now=at + HOUR)
            return
        if row.status != "pending":
            break
        at = row.available_at
    if failure != "503":
        assert row.status == "awaiting_publication"
        assert not OfficialIncident.objects.exists()
        return
    assert row.status == "failed"
    incident = OfficialIncident.objects.get()
    assert incident.kind == "collection_failed"
    # It is asked again by itself: no news.
    assert not _mailed("official_schedule_incidents", at + 2 * DAY)
    resource = OfficialResource.objects.get()
    stop_official_resource(resource.pk, actor=system.admin, expected_revision=1, reason="Hold")
    assert recheck_official_incident(incident.pk, actor=system.admin, now=at)
    check = OfficialRequest.objects.get(product="plan", status="pending")
    provider.failure = ""
    assert run_official_publication(check.pk, client=provider, now=at)
    assert OfficialResource.objects.get().state == "stopped"
    assert OfficialIncident.objects.get().status == "resolved"


def _shared_plan(monkeypatch: pytest.MonkeyPatch) -> tuple[Publications, OfficialRequest]:
    """The day's plan request alone: the plant's own job, which would ask first, has ended."""
    system, _, provider, job = _job(monkeypatch, 1)
    assert revoke_official_schedule(job.mapping_id, actor=system.admin)
    assert not run_official_schedule_job(job.pk, now=NOW)
    return provider, OfficialRequest.objects.get(product="plan")


def test_an_unforeseen_error_in_the_plan_call_is_told_and_asked_no_more_often_than_a_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, row = _shared_plan(monkeypatch)
    provider.failure = "unforeseen"
    MarketAccount.objects.update_or_create(
        pk=1, defaults={"last_call": "plan", "last_call_status": "503"}
    )

    assert not run_official_publication(row.pk, client=provider, now=NOW)

    incident = OfficialIncident.objects.get()
    assert (incident.product, incident.kind) == ("plan", "collection_failed")
    assert OfficialAttempt.objects.get(request=row).status == "failed"
    assert alarm_count("official_schedule_incidents", NOW) == 1
    account = MarketAccount.objects.get()
    assert (account.last_call, account.last_call_status) == ("plan", "503")

    for turn in range(1, 40):
        run_official_publication(row.pk, client=provider, now=NOW + turn * timedelta(minutes=5))
    assert 2 <= len(provider.sent) <= 7

    provider.failure = ""
    row.refresh_from_db()
    assert row.status == "pending"
    assert run_official_publication(row.pk, client=provider, now=row.available_at)
    assert OfficialIncident.objects.get().status == "resolved"


def test_an_unforeseen_error_before_the_plan_call_is_told_without_a_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, row = _shared_plan(monkeypatch)

    def broken(*_args: object, **_kwargs: object) -> None:
        raise TypeError("a stored unit nobody can read")

    monkeypatch.setattr(OfficialPublications, "resolve", broken)
    assert not run_official_publication(row.pk, client=provider, now=NOW)

    row.refresh_from_db()
    assert (row.status, row.available_at >= NOW + timedelta(minutes=30)) == ("pending", True)
    assert OfficialIncident.objects.get().kind == "collection_failed"
    assert provider.sent == []


def test_only_several_lost_workers_in_a_row_count_as_a_failed_plan_collection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, row = _shared_plan(monkeypatch)
    provider.failure = "lost_worker"
    at = NOW
    for lost in (1, 2, 3):
        assert not OfficialIncident.objects.exists()
        with pytest.raises(WorkerLost):
            run_official_publication(row.pk, client=provider, now=at)
        at += LEASE + timedelta(minutes=1)
        recover_expired(at)
        row.refresh_from_db()
        assert row.status == "pending"
        assert (row.available_at == at) == (lost < 3)

    assert set(OfficialAttempt.objects.filter(request=row).values_list("status", flat=True)) == {
        "uncertain"
    }
    assert OfficialIncident.objects.get().kind == "collection_failed"
    assert row.available_at >= at + timedelta(minutes=30)
    provider.failure = ""
    assert run_official_publication(row.pk, client=provider, now=row.available_at)
    assert OfficialIncident.objects.get().status == "resolved"


def test_a_plan_request_locked_elsewhere_ends_quietly_and_is_collected_later(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, row = _shared_plan(monkeypatch)
    assert reserve(NOW) == (PUBLICATION, row.pk)

    with row_locked_elsewhere(OfficialRequest, row.pk), short_lock_timeout():
        assert not run_official_publication(row.pk, client=provider, now=NOW)

    assert provider.sent == []
    assert not OfficialAttempt.objects.filter(request=row).exists()
    account = MarketAccount.objects.get()
    assert (account.kind, account.reserved_until, account.lease_token) == ("", None, None)
    assert run_official_publication(row.pk, client=provider, now=NOW)


@pytest.mark.parametrize("during", ["resolving", "plan_call"])
def test_a_database_fault_is_no_verdict_on_the_plan(
    monkeypatch: pytest.MonkeyPatch, during: str
) -> None:
    provider, row = _shared_plan(monkeypatch)

    def unreachable(*_args: object, **_kwargs: object) -> None:
        raise OperationalError("the connection was lost")

    with monkeypatch.context() as patch:
        if during == "resolving":
            patch.setattr(OfficialPublications, "resolve", unreachable)
        else:
            provider.failure = "database"
        with pytest.raises(OperationalError):
            run_official_publication(row.pk, client=provider, now=NOW)

    assert not MarketAccount.objects.get().lease_token
    assert not OfficialIncident.objects.exists()
    provider.failure = ""
    at = NOW + LEASE + timedelta(minutes=1)
    recover_expired(at)
    assert run_official_publication(row.pk, client=provider, now=at)


def _lose_worker(provider: Publications, row: OfficialRequest) -> datetime:
    provider.failure = "lost_worker"
    with pytest.raises(WorkerLost):
        run_official_publication(row.pk, client=provider, now=NOW)
    return NOW + LEASE + timedelta(minutes=1)


@pytest.mark.parametrize("model", [OfficialResource, OfficialRequest])
def test_a_lost_plan_read_locked_elsewhere_is_recovered_in_a_later_cycle(
    monkeypatch: pytest.MonkeyPatch, model: type[Model]
) -> None:
    provider, row = _shared_plan(monkeypatch)
    at = _lose_worker(provider, row)
    assert row.resource_id is not None
    locked = row.resource_id if model is OfficialResource else row.pk

    with row_locked_elsewhere(model, locked), short_lock_timeout():
        recover_expired(at)
        row.refresh_from_db()
        assert row.status == "running"

    recover_expired(at)
    row.refresh_from_db()
    assert row.status == "pending"


def test_a_lost_plan_read_of_a_stopped_unit_is_not_asked_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, row = _shared_plan(monkeypatch)
    at = _lose_worker(provider, row)
    resource = OfficialResource.objects.get()
    stop_official_resource(
        resource.pk,
        actor=User.objects.get(is_superuser=True),
        expected_revision=resource.revision,
        reason="Retired",
    )

    recover_expired(at)

    row.refresh_from_db()
    assert (row.status, row.finished_at) == ("superseded", at)
    assert OfficialAttempt.objects.get(request=row).status == "uncertain"
    assert not OfficialIncident.objects.exists()


def test_a_lost_console_query_is_not_asked_again_and_opens_no_alarm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    system, _ = make_plant(monkeypatch)
    provider = JobProvider()
    form = ScheduleCatalogForm({"effective_date": TODAY, "organization_id": 31})

    def lost(*_args: object, **_kwargs: object) -> None:
        raise WorkerLost

    with monkeypatch.context() as patch:
        patch.setattr(provider, "schedule_units", lost)
        with pytest.raises(WorkerLost):
            form.lookup(actor=system.admin, client=provider)
    request = OfficialRequest.objects.get(purpose="console", status="running")
    assert request.lease_expires_at is not None

    recover_expired(request.lease_expires_at)

    request.refresh_from_db()
    assert request.status == "superseded"
    assert OfficialAttempt.objects.get(request=request).status == "uncertain"
    assert not OfficialIncident.objects.exists()


def test_only_the_failed_catalogue_can_resolve_its_incident(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.background.clock import Clock
    from pyracast.metering.market_controls import recheck_official_incident
    from pyracast.metering.official_acquisition import Acquisition, Scope
    from pyracast.metering.official_publications import OfficialPublications

    system, _ = make_plant(monkeypatch)
    provider = JobProvider()
    provider.catalog_error = EpiasError(
        "invalid_epias_schema", call=EpiasCall.PLANT_LIST, received=True
    )
    publications = OfficialPublications(provider, Acquisition(Clock(NOW)))
    with pytest.raises(EpiasError, match="invalid_epias_schema"):
        publications.catalogue(Scope("plant_list", TODAY, {}), None)
    incident = OfficialIncident.objects.get()
    assert incident.resource_id is None
    provider.catalog_error = None
    assert publications.catalogue(Scope("plant_list", TODAY - DAY, {}), None)
    assert health_count("official_schedule_incidents", NOW + 2 * DAY) == 1
    assert recheck_official_incident(incident.pk, actor=system.admin, now=NOW)
    request = OfficialRequest.objects.get(status="pending")
    assert not recheck_official_incident(incident.pk, actor=system.admin, now=NOW + HOUR)
    assert run_official_publication(request.pk, client=provider, now=NOW + HOUR)
    assert not recheck_official_incident(incident.pk, actor=system.admin, now=NOW + 2 * HOUR)
    assert health_count("official_schedule_incidents", NOW) == 0


def test_concurrent_catalogue_claims_share_one_request_and_one_observation() -> None:
    from pyracast.background.clock import Clock
    from pyracast.metering.official_acquisition import Acquisition, Scope, demand
    from pyracast.metering.official_publications import OfficialPublications

    scope = Scope("units_by_org", TODAY, {"organization_id": UNIT.organization_id})

    def claim() -> int:
        return demand(scope, NOW, "catalogue").pk

    first, second = behind_open_transaction(claim, claim, expect_waiter="blocks")
    assert first == second
    provider = JobProvider()
    public = OfficialPublications(provider, Acquisition(Clock(NOW)))
    observed = public.catalogue(scope, None)
    reused = public.catalogue(scope, None)
    assert reused == observed
    assert provider.calls == [("units_by_org", TODAY)]
    assert OfficialAttempt.objects.get().request_id == first
    assert OfficialReceipt.objects.count() == 1


@pytest.mark.parametrize("answer", ["moved", "missing", "duplicate_id", "duplicate_eic"])
def test_unsubscribed_collection_requires_a_unique_dated_identity(
    monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    resource = OfficialResource.objects.create(
        uevcb_eic=UNIT.uevcb_eic,
        opened_at=NOW - DAY,
        last_org_id=UNIT.organization_id,
        last_uevcb_id=UNIT.uevcb_id,
        last_identity_date=TODAY - DAY,
    )
    seed_official_requests(kgup_day_bounds(TODAY)[0])
    assert not OfficialRequest.objects.exists()
    seed_official_requests(NOW)
    request = OfficialRequest.objects.get()
    provider = Publications()
    provider.known_units = ()
    moved = EpiasScheduleUnit(999, UNIT.uevcb_eic, "Solar")
    rows = {
        "moved": ((32, moved),),
        "missing": (),
        "duplicate_id": ((32, moved), (33, replace(moved, eic=MOVED_UNIT.uevcb_eic))),
        "duplicate_eic": ((32, moved), (33, replace(moved, id=840))),
    }
    monkeypatch.setattr(provider, "schedule_organizations", lambda *_a, **_kw: (32, 33))
    monkeypatch.setattr(provider, "bulk_schedule_units", lambda *_a, **_kw: rows[answer])
    result = run_official_publication(request.pk, client=provider, now=NOW)
    assert not run_official_publication(request.pk, client=provider, now=NOW)
    resource.refresh_from_db()
    if answer == "moved":
        assert result
        assert provider.sent == [999]
        assert (resource.last_org_id, resource.last_uevcb_id) == (32, 999)
        assert OfficialEdition.objects.get(product="plan").uevcb_eic == UNIT.uevcb_eic
        assert not OfficialIncident.objects.exists()
    else:
        assert not result
        assert not provider.sent
        assert resource.last_identity_date == TODAY - DAY
        assert OfficialIncident.objects.get(resource=resource).kind == "identity_broken"
        assert not OfficialEdition.objects.filter(product="plan").exists()


def test_single_unit_live_shape_links_official_edition_and_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    meter = connect(plant, system.admin)
    provider = Publications()
    monkeypatch.setattr("pyracast.metering.official_schedules.get_epias_client", lambda: provider)
    earlier = discover_official_schedule_mapping(meter.pk, meter.revision, now=NOW)
    assert earlier is not None
    earlier.ends_before = TODAY - 2 * DAY
    earlier.save(update_fields=("ends_before",))
    current = discover_official_schedule_mapping(meter.pk, meter.revision, now=NOW)
    assert current is not None
    assert current.pk != earlier.pk
    assert current.starts_on == earlier.ends_before
    enqueue_official_schedule_jobs(NOW)
    job = OfficialScheduleJob.objects.get(mapping=current, target_date=TODAY)
    assert run_official_schedule_job(job.pk, now=NOW)
    link = OfficialInput.objects.select_related("receipt", "edition").get()
    assert link.receipt.mapping_id == current.pk
    assert link.uevcb_eic == link.edition.uevcb_eic == UNIT.uevcb_eic
    assert link.receipt.target_date == link.edition.target_date == TODAY
    assert (link.edition.coherence_proof, link.edition.page_count) == ("single_page", 1)
    assert OfficialReceipt.objects.get(edition=link.edition).attempt.status == "succeeded"
    with pytest.raises(IntegrityError), transaction.atomic():
        OfficialInput.objects.filter(pk=link.pk).update(uevcb_id=999)


@pytest.mark.parametrize("expired", [False, True])
def test_a_lost_or_expired_permit_releases_the_request(
    monkeypatch: pytest.MonkeyPatch, expired: bool
) -> None:
    from pyracast.metering.official_acquisition import Scope, demand

    _, _, provider, job = _job(monkeypatch, 0)
    scope = Scope.plan(OfficialResource.objects.get(), TODAY)
    send = provider._data

    def lose_permit(*args: Any, **kwargs: Any) -> dict[str, object]:
        request = demand(scope, NOW, "daily")
        assert request.status == "running"
        assert request.lease_expires_at
        if not expired:
            MarketAccount.objects.update(lease_expires_at=NOW)
        retry = demand(scope, request.lease_expires_at if expired else NOW, "daily")
        assert retry.pk == request.pk
        assert retry.status == "pending"
        return send(*args, **kwargs)

    monkeypatch.setattr(provider, "_data", lose_permit)
    assert not run_official_schedule_job(job.pk, now=NOW)
    assert OfficialAttempt.objects.get(request__product="plan").status == "uncertain"
    assert not OfficialEdition.objects.filter(product="plan").exists()


@pytest.mark.parametrize(
    ("invalid", "code"),
    [
        ("pagination", "invalid_epias_pagination"),
        ("precision", "invalid_epias_energy"),
        ("nonfinite", "invalid_epias_energy"),
    ],
)
def test_malformed_unit_days_are_quarantined_before_any_edition_is_shared(
    monkeypatch: pytest.MonkeyPatch, invalid: str, code: str
) -> None:
    _, _, provider, job = _job(monkeypatch, 0)
    answer = JobProvider.first_kgup(provider, 31, 841, TODAY)
    if invalid == "pagination":
        answer = replace(answer, page_count=2)
    else:
        value = Decimal("NaN" if invalid == "nonfinite" else "0.0000001")
        first, *rest = answer.hours
        answer = replace(answer, hours=(replace(first, planned_mwh=value), *rest))
    monkeypatch.setattr(provider, "first_kgup", lambda *_a, **_kw: answer)
    assert not run_official_schedule_job(job.pk, now=NOW)
    assert not OfficialEdition.objects.filter(product="plan").exists()
    assert not OfficialScheduleSnapshot.objects.exists()
    assert OfficialIncident.objects.get().last_error == code
    assert OfficialAttempt.objects.get(request__product="plan").quarantine_payload == {
        "error": code
    }


@pytest.mark.parametrize("recheck", [False, True])
@pytest.mark.parametrize("status", [404, 503])
def test_a_failed_catalogue_bounds_the_dependent_plan(
    monkeypatch: pytest.MonkeyPatch, recheck: bool, status: int
) -> None:
    system, _, provider, job = _job(monkeypatch, 1)
    if recheck:
        provider.failure = "schema"
        assert not run_official_schedule_job(job.pk, now=NOW)
        incident = OfficialIncident.objects.get()
        assert recheck_official_incident(incident.pk, actor=system.admin, now=NOW + DAY)
    assert revoke_official_schedule(job.mapping_id, actor=system.admin)
    at = NOW + DAY
    if not recheck:
        seed_official_requests(at)
    row = OfficialRequest.objects.get(product="plan", status="pending", available_at=at)
    provider.refusals["units_by_org"] = refused("units_by_org", status)
    provider.calls.clear()
    for _ in range(6):
        if row.retry_until and row.retry_until <= at:
            catalogue = OfficialRequest.objects.get(
                product="units_by_org", target_date=row.target_date
            )
            assert not run_official_publication(catalogue.pk, client=provider, now=at)
        assert not run_official_publication(row.pk, client=provider, now=at)
        row.refresh_from_db()
        if row.status != "pending" or recheck:
            break
        at = row.available_at
    assert row.status == "failed"
    assert row.finished_at
    assert row.last_call_status == str(status)
    assert not run_official_publication(row.pk, client=provider, now=at + DAY)
    assert len(provider.calls) == (1 if recheck or status == 404 else 6)
    assert OfficialIncident.objects.get(product="units_by_org").occurrence_count == 1
    assert OfficialIncident.objects.filter(product="plan", status="open").count() == int(recheck)


@pytest.mark.parametrize("status", [400, 503])
def test_console_refusal_can_be_corrected_without_an_alarm(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    system, _ = make_plant(monkeypatch)
    provider = JobProvider()
    form = ScheduleCatalogForm({"effective_date": TODAY, "organization_id": 31})
    provider.refusals["units_by_org"] = refused("units_by_org", status)
    with pytest.raises(EpiasError, match="epias_request_failed"):
        form.lookup(actor=system.admin, client=provider)
    assert health_count("official_schedule_incidents", NOW) == 0
    assert not OfficialRequest.objects.filter(status="pending").exists()
    provider.refusals.clear()
    assert form.lookup(actor=system.admin, client=provider).units[0].id == 841
    assert form.lookup(actor=system.admin, client=provider).units[0].id == 841
    assert provider.calls == [("units_by_org", TODAY)] * 2


@pytest.mark.parametrize("action", ["lookup", "save", "refused", "paused"])
def test_console_can_retry_a_scheduled_catalogue_without_resetting_its_budget(
    monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    from pyracast.metering.official_acquisition import Scope, demand

    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    system, plant = make_plant(monkeypatch)
    provider = JobProvider()
    request = demand(Scope("units_by_org", TODAY, {"organization_id": 31}), NOW, "catalogue")
    provider.refusals["units_by_org"] = refused("units_by_org", 429 if action == "paused" else 503)
    assert not run_official_publication(request.pk, client=provider, now=NOW)
    request.refresh_from_db()
    retry_at = request.available_at
    assert retry_at == NOW + timedelta(minutes=15 if action == "paused" else 30)
    assert request.status == "pending"
    assert not run_official_publication(request.pk, client=provider, now=NOW)
    form = ScheduleCatalogForm({"effective_date": TODAY, "organization_id": 31})
    if action == "paused":
        with pytest.raises(EpiasError, match="market_account_unavailable"):
            form.lookup(actor=system.admin, client=provider)
        request.refresh_from_db()
        assert (request.available_at, request.attempts) == (retry_at, 0)
        assert provider.calls == [("units_by_org", TODAY)]
        return
    if action == "refused":
        with pytest.raises(EpiasError, match="epias_request_failed"):
            form.lookup(actor=system.admin, client=provider)
    else:
        provider.refusals.clear()
        if action == "save":
            assert configure_official_schedule(
                plant.pk,
                actor=system.admin,
                starts_on=TODAY,
                ends_before=None,
                units=(UNIT,),
                client=provider,
            )
        assert form.lookup(actor=system.admin, client=provider).units[0].id == 841
        assert not run_official_publication(request.pk, client=provider, now=retry_at)
    request.refresh_from_db()
    assert request.status == ("pending" if action == "refused" else "succeeded")
    assert (request.purpose, request.attempts) == ("catalogue", 2)
    assert OfficialAttempt.objects.filter(request=request).count() == 2
    assert provider.calls.count(("units_by_org", TODAY)) == 2
    assert not OfficialIncident.objects.exists()


def test_a_stale_catalogue_failure_cannot_settle_the_dependent_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, provider, job = _job(monkeypatch, 0)
    assert revoke_official_schedule(job.mapping_id, actor=system.admin)
    seed_official_requests(NOW + DAY)
    request = OfficialRequest.objects.get(product="plan", target_date=TODAY + DAY)

    def lost(*args: Any, **kwargs: Any) -> None:
        MarketAccount.objects.update(lease_expires_at=NOW)
        raise refused("units_by_org", 404)

    monkeypatch.setattr(provider, "schedule_units", lost)
    assert not run_official_publication(request.pk, now=NOW + DAY, client=provider)
    request.refresh_from_db()
    assert (request.status, request.available_at, request.last_error) == ("pending", NOW + DAY, "")
    assert not OfficialIncident.objects.exists()


def test_a_discovery_retry_repairs_a_terminal_catalogue_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.models import ScheduleDiscoveryJob
    from pyracast.metering.official_schedule_discovery import (
        enqueue_discovery,
        run_official_schedule_discovery,
    )

    system, plant = make_plant(monkeypatch)
    connect(plant, system.admin)
    provider = JobProvider()
    monkeypatch.setattr("pyracast.metering.official_schedules.get_epias_client", lambda: provider)
    enqueue_discovery(NOW)
    job = ScheduleDiscoveryJob.objects.get()
    provider.catalog_error = EpiasError("invalid_epias_schema", received=True, retryable=True)
    assert not run_official_schedule_discovery(job.pk, now=NOW)
    incident = OfficialIncident.objects.get(status="open")
    job.refresh_from_db()
    assert job.status == "pending"
    provider.catalog_error = None
    assert run_official_schedule_discovery(job.pk, now=job.available_at)
    incident.refresh_from_db()
    assert incident.status == "resolved"
    assert provider.discovery_days == [TODAY, TODAY]


def test_manual_save_and_discovery_can_repair_a_failed_catalogue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    meter = connect(plant, system.admin)
    provider = JobProvider()
    provider.refusals["plant_list"] = refused("plant_list", 404)
    with pytest.raises(EpiasError, match="epias_request_failed"):
        discover_official_schedule_mapping(meter.pk, meter.revision, now=NOW, client=provider)
    incident = OfficialIncident.objects.get()
    provider.refusals.clear()
    assert discover_official_schedule_mapping(meter.pk, meter.revision, now=NOW, client=provider)
    incident.refresh_from_db()
    assert incident.status == "resolved"
    assert provider.calls.count(("plant_list", TODAY)) == 2
    provider.refusals["units_by_org"] = refused("units_by_org", 404)
    with pytest.raises(EpiasError, match="epias_request_failed"):
        configure_official_schedule(
            plant.pk,
            actor=system.admin,
            starts_on=TODAY,
            ends_before=None,
            units=(UNIT,),
            client=provider,
        )
    provider.refusals.clear()
    assert configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=TODAY,
        ends_before=None,
        units=(UNIT,),
        client=provider,
    )
    assert provider.calls.count(("units_by_org", TODAY)) == 2


@pytest.mark.parametrize("action", ["retry", "backfill"])
def test_operator_repair_after_a_terminal_shared_failure(
    monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    from pyracast.metering.official_schedule_scheduler import queue_official_schedule_backfill

    system, plant, provider, job = _job(monkeypatch, 0)
    provider.error = refused("plan", 404)
    monkeypatch.setattr(provider, "first_kgup", JobProvider.first_kgup.__get__(provider))
    at = NOW + 365 * DAY + 7 * HOUR + timedelta(minutes=30)
    # The day leaves the collected year, and no past day needs its plan.
    assert record_first_day(system.admin, at.date(), expected=0)
    assert not run_official_schedule_job(job.pk, now=at)
    job.refresh_from_db()
    assert (job.status, job.automatic_returns) == ("failed", 0)
    incident = OfficialIncident.objects.get()
    provider.error = None
    if action == "retry":
        assert retry_missed_official_schedules(system.admin, plant.pk, now=at) == 1
    else:
        assert queue_official_schedule_backfill(system.admin, plant.pk, TODAY, TODAY, now=at) == 1
    incident.refresh_from_db()
    assert incident.status == "open"
    assert run_official_schedule_job(job.pk, now=at)
    assert provider.requests == [TODAY, TODAY]
    incident.refresh_from_db()
    assert incident.status == "resolved"


def test_newer_publication_retries_the_current_mapping_without_another_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering import official_schedules
    from pyracast.metering.official_publications import OfficialPublications
    from pyracast.metering.official_schedule_publication import ScheduleRead

    _, _, provider, job = _job(monkeypatch, 0)
    original = official_schedules.read_official_schedule

    def corrected(*args: Any) -> ScheduleRead:
        read = original(*args)
        publications = args[2]
        assert isinstance(publications, OfficialPublications)
        provider.values[841] = 5
        publications.acquisition.refresh = True
        original(*args)
        return read

    with monkeypatch.context() as patch:
        patch.setattr(official_schedules, "read_official_schedule", corrected)
        assert not run_official_schedule_job(job.pk, now=NOW)
    assert not OfficialScheduleSnapshot.objects.exists()
    job.refresh_from_db()
    assert job.status == "pending"
    assert run_official_schedule_job(job.pk, now=job.available_at)
    assert OfficialInput.objects.get().edition.edition_number == 2
    assert provider.sent == [841, 841]


def test_stop_during_retryable_failure_suppresses_all_ordinary_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.official_acquisition import Scope, demand

    system, _, _, job = _job(monkeypatch, 0)
    assert revoke_official_schedule(job.mapping_id, actor=system.admin)
    resource = OfficialResource.objects.get()
    row = OfficialRequest.objects.get(resource=resource)
    provider = JobProvider()
    supersede_official_schedule_job(
        job,
        now=NOW,
        competing=[(PUBLICATION, row.pk)],
        expect_next=(PUBLICATION, row.pk),
    )

    def stop() -> None:
        stop_official_resource(
            resource.pk, actor=system.admin, expected_revision=1, reason="Retired"
        )

    provider.before_reply = stop
    provider.error = refused("plan", 503)
    assert not run_official_publication(row.pk, now=NOW, client=provider)
    row.refresh_from_db()
    assert row.status == "superseded"
    seed_official_requests(NOW + DAY)
    with pytest.raises(EpiasError, match="market_request_cancelled"):
        demand(Scope.plan(resource, TODAY + DAY), NOW + DAY, "daily")
    assert not OfficialRequest.objects.filter(resource=resource, status="pending").exists()
    assert provider.requests == [TODAY]


@pytest.mark.parametrize("outcome", ["pending", "failed"])
def test_private_job_honours_the_shared_outcome(
    monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    _, _, provider, job = _job(monkeypatch, 1)
    OfficialScheduleJob.objects.filter(pk=job.pk).update(available_at=NOW + timedelta(minutes=1))
    provider.failure = "503" if outcome == "pending" else "schema"
    request = OfficialRequest.objects.get(product="plan")
    assert not run_official_publication(request.pk, now=NOW, client=provider)
    request.refresh_from_db()
    assert provider.sent == [999]
    assert request.status == outcome
    assert not run_official_schedule_job(job.pk, now=NOW + timedelta(minutes=1))
    job.refresh_from_db()
    assert provider.sent == [999]
    assert job.status == "pending"
    if outcome == "pending":
        assert request.available_at == NOW + timedelta(minutes=30)
        assert job.available_at == NOW + timedelta(minutes=31)
        assert (job.last_error, job.last_call_status) == ("epias_provider_failure", "503")
    else:
        assert job.last_error == "epias_response_changed"
        assert job.response_changed_at
        assert job.automatic_returns == 1


@pytest.mark.parametrize("path", ["restore", "approval", "scheduler"])
def test_returning_subscription_immediately_restores_the_open_alarm(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    from pyracast.accounts.authorization import Member
    from pyracast.regions.models import Region
    from pyracast.trash import restore_region, trash_region
    from tests.support.approvals import approve_region

    system, _, provider, job = _job(monkeypatch, 1)
    provider.failure = "schema"
    assert not run_official_schedule_job(job.pk, now=NOW)
    resource = OfficialResource.objects.get()
    if path == "restore":
        trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    else:
        OfficialSubscription.objects.all().delete()
        Region.objects.filter(pk=system.region.pk).update(status="pending")
    stop_official_resource(resource.pk, actor=system.admin, expected_revision=1, reason="Pause")
    assert health_count("stopped_official_schedule_incidents", NOW) == 1
    if path == "restore":
        restore_region(Member(system.member), system.tenant.pk, system.region.pk)
    elif path == "approval":
        approve_region(system.admin, system.region.pk, NOW, verified_market_code=False)
    else:
        seed_official_requests(NOW)
    resource.refresh_from_db()
    assert (resource.state, resource.reopen_origin) == ("active", "subscriber")
    assert OfficialSubscription.objects.get(resource=resource).active
    report = delivery_health(NOW)
    assert report.alarms["official_schedule_incidents"] == 1
    assert report.counts["stopped_official_schedule_incidents"] == 0


def test_only_due_public_work_blocks_retrospective_computation() -> None:
    from pyracast.method_forecasts.retrospective_throttle import live_work_open

    row = OfficialRequest.objects.create(
        product="plant_list",
        purpose="catalogue",
        scope_key="a" * 64,
        target_date=TODAY,
        available_at=NOW,
        provider_pause_until=NOW + HOUR,
    )
    assert not live_work_open(NOW)
    assert not run_official_publication(row.pk, client=JobProvider(), now=NOW)
    assert live_work_open(NOW + HOUR)
    row.refresh_from_db()
    assert row.attempts == 0


def test_multi_unit_collection_yields_the_account_between_units_for_higher_priority_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.market_admission import reserve
    from pyracast.metering.market_priority import PLAN
    from tests.support.trash_operations import sibling_plant

    system, _, provider, job = _job(monkeypatch, 0, 1)
    assert job.retry_until is not None
    other = sibling_plant(system)
    other_mapping = configure_official_schedule(
        other.pk,
        actor=system.admin,
        starts_on=TODAY - DAY,
        ends_before=TODAY,
        units=(UNIT,),
        client=provider,
    )
    urgent = OfficialScheduleJob.objects.create(
        mapping=other_mapping,
        target_date=TODAY - DAY,
        available_at=NOW + HOUR,
        retry_until=NOW + timedelta(minutes=15),
    )
    assert urgent.retry_until is not None
    assert urgent.retry_until < job.retry_until
    send = provider._data

    def preempt(*args: Any, **kwargs: Any) -> dict[str, object]:
        result = send(*args, **kwargs)
        OfficialScheduleJob.objects.filter(pk=urgent.pk).update(available_at=NOW)
        return result

    monkeypatch.setattr(provider, "_data", preempt)
    assert not run_official_schedule_job(job.pk, now=NOW)
    assert provider.sent == [UNIT.uevcb_id]
    assert OfficialEdition.objects.filter(product="plan", uevcb_eic=UNIT.uevcb_eic).count() == 1
    assert not OfficialEdition.objects.filter(
        product="plan", uevcb_eic=MOVED_UNIT.uevcb_eic
    ).exists()
    assert not OfficialScheduleSnapshot.objects.exists()
    assert not OfficialIncident.objects.exists()
    job.refresh_from_db()
    assert (job.status, job.attempts) == ("pending", 0)
    assert reserve(NOW) == (PLAN, urgent.pk)


def test_abandon_ignores_a_request_whose_lease_has_already_moved_on() -> None:
    from uuid import uuid4

    from pyracast.metering.official_acquisition import Scope, abandon, demand

    scope = Scope("plant_list", TODAY, {})
    request = demand(scope, NOW, "catalogue")
    first_lease, second_lease = uuid4(), uuid4()
    OfficialRequest.objects.filter(pk=request.pk).update(
        status="running", lease_token=first_lease, lease_expires_at=NOW + HOUR
    )
    stale = OfficialRequest.objects.get(pk=request.pk)
    OfficialRequest.objects.filter(pk=request.pk).update(
        lease_token=second_lease, lease_expires_at=NOW + 2 * HOUR
    )
    active_attempt = OfficialAttempt.objects.create(
        request=request, permit_token=second_lease, status="started", started_at=NOW
    )
    abandon(stale, NOW)
    request.refresh_from_db()
    active_attempt.refresh_from_db()
    assert (request.status, request.lease_token) == ("running", second_lease)
    assert (active_attempt.status, active_attempt.finished_at) == ("started", None)


def test_standalone_acquisition_refuses_when_the_market_account_is_busy() -> None:
    from uuid import uuid4

    from pyracast.background.clock import Clock
    from pyracast.metering.market_admission import grant, may_claim
    from pyracast.metering.market_priority import CONSOLE
    from pyracast.metering.official_acquisition import Acquisition, Scope
    from pyracast.metering.official_publications import OfficialPublications

    active_token = uuid4()
    with transaction.atomic():
        assert may_claim(CONSOLE, 1, NOW)
        grant(CONSOLE, 1, active_token, NOW + HOUR)
    provider = JobProvider()
    publications = OfficialPublications(provider, Acquisition(Clock(NOW)))
    with pytest.raises(EpiasError, match="market_account_unavailable") as refusal:
        publications.catalogue(Scope("plant_list", TODAY, {}), None)
    assert not refusal.value.retryable
    assert provider.calls == []
    assert not OfficialAttempt.objects.exists()
    assert OfficialRequest.objects.get().status == "pending"
    assert MarketAccount.objects.get(pk=1).lease_token == active_token


def test_begin_cancels_when_another_transaction_claims_the_pending_request_first() -> None:
    from uuid import uuid4

    from pyracast.background.clock import Clock
    from pyracast.metering.official_acquisition import Acquisition, Scope, demand
    from pyracast.metering.official_publications import OfficialPublications

    scope = Scope("units_by_org", TODAY, {"organization_id": UNIT.organization_id})
    request = demand(scope, NOW, "catalogue")
    other_lease = uuid4()
    provider = JobProvider()

    def claim_first() -> None:
        locked = OfficialRequest.objects.select_for_update().get(pk=request.pk)
        locked.status = "running"
        locked.lease_token = other_lease
        locked.lease_expires_at = NOW + HOUR
        locked.save()

    def lose_race() -> None:
        publications = OfficialPublications(provider, Acquisition(Clock(NOW)))
        with pytest.raises(EpiasError, match="market_request_cancelled") as refusal:
            publications.catalogue(scope, None)
        assert not refusal.value.retryable

    behind_open_transaction(claim_first, lose_race, expect_waiter="blocks")
    assert provider.calls == []
    assert not OfficialAttempt.objects.exists()
    request.refresh_from_db()
    assert (request.status, request.lease_token) == ("running", other_lease)


def test_historical_outage_stops_returning_past_the_history_horizon() -> None:
    from pyracast.background.retry_policy import PROVIDER_JOB
    from pyracast.metering.official_acquisition import Scope, demand
    from pyracast.metering.official_schedule_policy import HISTORY_DAYS

    resource = OfficialResource.objects.create(
        uevcb_eic=UNIT.uevcb_eic,
        opened_at=NOW,
        last_org_id=UNIT.organization_id,
        last_uevcb_id=UNIT.uevcb_id,
        last_identity_date=TODAY,
    )
    old_day = TODAY - HISTORY_DAYS * DAY
    request = demand(Scope.plan(resource, old_day), NOW, "history")
    provider = JobProvider()
    provider.error = refused("plan", 503)
    at = NOW
    for _ in range(PROVIDER_JOB.max_attempts + 1):
        assert not run_official_publication(request.pk, client=provider, now=at)
        request.refresh_from_db()
        if request.status != "pending":
            break
        at = request.available_at
    assert (request.status, request.automatic_returns, request.attempts) == (
        "failed",
        0,
        PROVIDER_JOB.max_attempts,
    )
    assert OfficialIncident.objects.get(resource=resource, target_date=old_day).kind == (
        "collection_failed"
    )


def test_deadline_exceeded_refunds_the_attempt_without_opening_an_incident(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.official_acquisition import Scope, demand

    resource = OfficialResource.objects.create(
        uevcb_eic=UNIT.uevcb_eic,
        opened_at=NOW,
        last_org_id=UNIT.organization_id,
        last_uevcb_id=UNIT.uevcb_id,
        last_identity_date=TODAY,
    )
    request = demand(Scope.plan(resource, TODAY), NOW, "daily")
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    provider = JobProvider()
    provider.error = EpiasError("epias_deadline_exceeded", call=EpiasCall.PLAN)
    assert not run_official_publication(request.pk, client=provider, now=NOW)
    request.refresh_from_db()
    assert (request.status, request.attempts, request.last_error) == (
        "pending",
        0,
        "epias_deadline_exceeded",
    )
    assert request.available_at == NOW
    assert OfficialAttempt.objects.get(request=request).status == "failed"
    assert not OfficialIncident.objects.exists()


def test_unit_evidence_conversion_rejects_catalogue_editions() -> None:
    from pyracast.background.clock import Clock
    from pyracast.metering.official_acquisition import Acquisition, Scope
    from pyracast.metering.official_evidence import as_day
    from pyracast.metering.official_publications import OfficialPublications

    publications = OfficialPublications(JobProvider(), Acquisition(Clock(NOW)))
    assert publications.catalogue(Scope("plant_list", TODAY, {}), None)
    catalogue_edition = OfficialEdition.objects.get(product="plant_list")
    with pytest.raises(ValueError, match="Expected a unit edition"):
        as_day(catalogue_edition)


@pytest.mark.parametrize(
    "batch",
    [(), tuple(range(1, SCHEDULE_ORG_BATCH + 2))],
    ids=["empty", "oversized"],
)
def test_bulk_unit_lookup_rejects_empty_and_oversized_organization_batches(
    batch: tuple[int, ...],
) -> None:
    from pyracast.background.clock import Clock
    from pyracast.metering.official_acquisition import Acquisition
    from pyracast.metering.official_publications import OfficialPublications

    provider = JobProvider()
    publications = OfficialPublications(provider, Acquisition(Clock(NOW)))
    with pytest.raises(EpiasError, match="invalid_epias_schedule_identity") as refusal:
        publications.bulk_schedule_units(batch, TODAY)
    assert not refusal.value.retryable
    assert provider.calls == []
    assert not OfficialRequest.objects.exists()


def test_unsubscribed_resolution_discovers_a_hintless_unit_and_rejects_duplicate_org_eic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hintless = OfficialResource.objects.create(uevcb_eic=UNIT.uevcb_eic, opened_at=NOW - DAY)
    seed_official_requests(NOW)
    request = OfficialRequest.objects.get(resource=hintless)
    provider = Publications()
    assert run_official_publication(request.pk, client=provider, now=NOW)
    assert ("units_by_org", TODAY) not in provider.calls
    assert ("organization_list", TODAY) in provider.calls
    assert ("unit_check", TODAY) in provider.calls
    assert provider.sent == [UNIT.uevcb_id]
    hintless.refresh_from_db()
    assert (hintless.last_org_id, hintless.last_uevcb_id, hintless.last_identity_date) == (
        UNIT.organization_id,
        UNIT.uevcb_id,
        TODAY,
    )

    ambiguous = OfficialResource.objects.create(
        uevcb_eic=MOVED_UNIT.uevcb_eic,
        opened_at=NOW - DAY,
        last_org_id=MOVED_UNIT.organization_id,
        last_uevcb_id=MOVED_UNIT.uevcb_id,
        last_identity_date=TODAY - DAY,
    )
    seed_official_requests(NOW)
    ambiguous_request = OfficialRequest.objects.get(resource=ambiguous)
    duplicate_provider = Publications()
    monkeypatch.setattr(
        duplicate_provider,
        "schedule_units",
        lambda *_a, **_kw: (
            EpiasScheduleUnit(MOVED_UNIT.uevcb_id, MOVED_UNIT.uevcb_eic, "First"),
            EpiasScheduleUnit(MOVED_UNIT.uevcb_id + 1, MOVED_UNIT.uevcb_eic, "Second"),
        ),
    )
    assert not run_official_publication(ambiguous_request.pk, client=duplicate_provider, now=NOW)
    assert ("organization_list", TODAY) not in duplicate_provider.calls
    assert duplicate_provider.sent == []
    assert OfficialIncident.objects.get(resource=ambiguous).kind == "identity_broken"
    assert not OfficialEdition.objects.filter(resource=ambiguous, product="plan").exists()


def test_shared_plan_edition_rejects_a_caller_with_conflicting_unit_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.background.clock import Clock
    from pyracast.metering.official_acquisition import Acquisition
    from pyracast.metering.official_evidence import UnitIdentity
    from pyracast.metering.official_publications import OfficialPublications

    _, _, provider, job = _job(monkeypatch, 0)
    assert run_official_schedule_job(job.pk, now=NOW)
    provider.sent.clear()
    publications = OfficialPublications(provider, Acquisition(Clock(NOW)))
    with pytest.raises(EpiasError, match="epias_schedule_identity_mismatch") as refusal:
        publications.plan(UnitIdentity(99, 999, UNIT.uevcb_eic), TODAY, None)
    assert not refusal.value.retryable
    assert provider.sent == []


def test_reconciling_a_concurrently_revoked_mapping_enrolls_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.official_subscriptions import reconcile_subscriptions

    system, plant = make_plant(monkeypatch)
    provider = JobProvider()
    mapping = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=TODAY,
        ends_before=None,
        units=(UNIT,),
        client=provider,
    )
    OfficialSubscription.objects.all().delete()
    OfficialResource.objects.all().delete()

    behind_open_transaction(
        lambda: revoke_official_schedule(mapping.pk, actor=system.admin),
        lambda: reconcile_subscriptions(NOW, mapping_id=mapping.pk),
        expect_waiter="blocks",
    )
    assert not OfficialResource.objects.exists()
    assert not OfficialSubscription.objects.exists()


def test_plans_continues_past_unit_failure_binds_by_identity_and_stops_on_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.background.clock import Clock
    from pyracast.metering.official_acquisition import Acquisition
    from pyracast.metering.official_evidence import UnitIdentity
    from pyracast.metering.official_publications import OfficialPublications

    system, _, provider, job = _job(monkeypatch, 0, 1)
    assert revoke_official_schedule(job.mapping_id, actor=system.admin)
    pending_pubs = list(
        OfficialRequest.objects.filter(status="pending").order_by("available_at", "pk")
    )
    supersede_official_schedule_job(
        job,
        now=NOW,
        competing=[(PUBLICATION, item.pk) for item in pending_pubs],
        expect_next=(PUBLICATION, pending_pubs[0].pk) if pending_pubs else None,
    )
    identities = (
        UnitIdentity(UNIT.organization_id, UNIT.uevcb_id, UNIT.uevcb_eic),
        UnitIdentity(MOVED_UNIT.organization_id, MOVED_UNIT.uevcb_id, MOVED_UNIT.uevcb_eic),
    )
    original = provider.first_kgup
    unit_errors: dict[int, EpiasError] = {}

    def failing(
        org: int, unit: int, day: date, *, deadline: float | None = None
    ) -> OfficialKgupDay:
        if unit in unit_errors:
            provider.sent.append(unit)
            raise unit_errors[unit]
        return original(org, unit, day, deadline=deadline)

    monkeypatch.setattr(provider, "first_kgup", failing)

    # Deadline on the first unit stops before sending the second unit.
    unit_errors[UNIT.uevcb_id] = EpiasError("epias_deadline_exceeded")
    publications = OfficialPublications(provider, Acquisition(Clock(NOW)))
    with pytest.raises(EpiasError, match="epias_deadline_exceeded"):
        publications.plans(identities, TODAY, None)
    assert provider.sent == [UNIT.uevcb_id]
    assert not OfficialEdition.objects.filter(product="plan").exists()

    # A unit-local failure on the first unit still commits the second unit and keeps the failure.
    provider.sent.clear()
    unit_errors[UNIT.uevcb_id] = EpiasError("epias_official_schedule_partial")
    with pytest.raises(EpiasError, match="epias_official_schedule_partial"):
        publications.plans(identities, TODAY, None)
    assert provider.sent == [UNIT.uevcb_id, MOVED_UNIT.uevcb_id]
    assert list(
        OfficialEdition.objects.filter(product="plan").values_list("uevcb_eic", flat=True)
    ) == [MOVED_UNIT.uevcb_eic]

    # Retry reuses the committed sibling and binds editions back to their requested unit identity.
    provider.sent.clear()
    unit_errors.clear()
    editions = OfficialPublications(provider, Acquisition(Clock(NOW + HOUR))).plans(
        identities, TODAY, None
    )
    assert provider.sent == [UNIT.uevcb_id]
    assert [ed.uevcb_eic for ed in editions] == [UNIT.uevcb_eic, MOVED_UNIT.uevcb_eic]
    assert not job.mapping.receipts.exists()


def test_plausibility_refusal_on_withheld_multi_unit_read_is_capacity_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, provider, job = _job(monkeypatch, 0, 1)
    provider.values[841] = 2000
    assert not run_official_schedule_job(job.pk, now=NOW)
    job.refresh_from_db()
    assert (job.status, job.last_error) == ("failed", "capacity_refused")
    assert job.capacity_refused_at is not None
    assert job.response_changed_at is None
    assert not job.mapping.receipts.exists()
    assert not OfficialScheduleSnapshot.objects.exists()
    counts = delivery_health(NOW).counts
    assert counts["official_schedule_capacity_refused"] == 1
    assert counts["market_response_changed"] == 0


def test_recheck_demands_fresh_observation_after_catalogue_failure_and_ignores_timestamp_shortcut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.official_schedule_runtime import actionable_official_collection_jobs

    system, plant, provider, job = _job(monkeypatch, 0)
    # Give the initial edition a retrieved_at ahead of the later recheck request.
    provider.retrieved_at = NOW + 5 * HOUR
    assert run_official_schedule_job(job.pk, now=NOW)
    assert provider.sent == [841]

    later = NOW + 2 * HOUR
    monkeypatch.setattr("django.utils.timezone.now", lambda: later)
    assert request_official_schedule_recheck(system.admin, plant.pk, TODAY, now=later)
    assert actionable_official_collection_jobs(later).exists()

    provider.catalog_error = EpiasError(
        "epias_request_failed", http_status=503, call=EpiasCall.UNITS_BY_ORG
    )
    assert not run_official_schedule_job(job.pk, now=later)
    job.refresh_from_db()
    assert job.status == "pending"
    assert job.attempts == 1
    assert job.last_call == EpiasCall.UNITS_BY_ORG
    assert provider.sent == [841]

    provider.catalog_error = None
    provider.values[841] = 7
    provider.retrieved_at = NOW
    retry = job.available_at
    monkeypatch.setattr("django.utils.timezone.now", lambda: retry)
    catalogue = OfficialRequest.objects.get(product="units_by_org", status="pending")
    assert run_official_publication(catalogue.pk, now=retry, client=provider)
    assert actionable_official_collection_jobs(retry).exists()
    assert run_official_schedule_job(job.pk, now=retry)
    assert provider.sent == [841, 841]
    receipt = job.mapping.receipts.get(recheck_requested_at=later)
    assert receipt.retrieved_at == NOW
    hours = official_schedule_hours(plant, *kgup_day_bounds(TODAY))
    assert len(hours) == 24
    assert {row.planned_mwh for row in hours} == {Decimal("7")}


def test_recheck_reuses_committed_sibling_after_catalogue_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.official_acquisition import Scope, demand
    from pyracast.metering.official_evidence import as_day

    first_id, second_id = UNIT.uevcb_id, MOVED_UNIT.uevcb_id
    system, plant, provider, job = _job(monkeypatch, 0, 1)
    assert run_official_schedule_job(job.pk, now=NOW)
    assert provider.sent == [first_id, second_id]

    later = NOW + 2 * HOUR
    monkeypatch.setattr("django.utils.timezone.now", lambda: later)
    assert request_official_schedule_recheck(system.admin, plant.pk, TODAY, now=later)

    provider.values[first_id] = 7
    provider.failure = "503"
    assert not run_official_schedule_job(job.pk, now=later)
    job.refresh_from_db()
    assert (job.status, job.attempts, job.last_call) == ("pending", 1, EpiasCall.PLAN)
    assert provider.sent == [first_id, second_id, first_id, second_id]

    retry = job.available_at
    monkeypatch.setattr("django.utils.timezone.now", lambda: retry)
    catalogue = demand(
        Scope("units_by_org", TODAY, {"organization_id": UNIT.organization_id}),
        retry,
        "catalogue",
        refresh=True,
    )
    provider.catalog_error = refused("units_by_org", 503)
    assert not run_official_publication(catalogue.pk, now=retry, client=provider)
    assert not run_official_schedule_job(job.pk, now=retry)
    job.refresh_from_db()
    assert (job.status, job.attempts, job.last_call) == ("pending", 2, EpiasCall.UNITS_BY_ORG)
    assert provider.sent == [first_id, second_id, first_id, second_id]

    provider.catalog_error = None
    provider.failure = ""
    pending = OfficialRequest.objects.filter(status="pending").values_list(
        "available_at", flat=True
    )
    final_at = max(job.available_at, *pending)
    monkeypatch.setattr("django.utils.timezone.now", lambda: final_at)
    assert run_official_publication(catalogue.pk, now=final_at, client=provider)
    assert run_official_schedule_job(job.pk, now=final_at)
    assert provider.sent == [first_id, second_id, first_id, second_id, second_id]
    receipt = job.mapping.receipts.get(recheck_requested_at=later)
    assert receipt.outcome == "withheld"
    assert {
        row.uevcb_id: as_day(row.edition).hours[0].planned_mwh
        for row in receipt.inputs.select_related("edition")
    } == {first_id: Decimal("7"), second_id: Decimal("6")}


def test_unit_evidence_rejects_empty_multi_page_and_zero_page_non_empty_days() -> None:
    from pyracast.epias import OfficialKgupDay, OfficialKgupHour, kgup_day_bounds
    from pyracast.metering.official_evidence import UnitIdentity, unit_evidence

    unit = UnitIdentity(UNIT.organization_id, UNIT.uevcb_id, UNIT.uevcb_eic)
    start, _ = kgup_day_bounds(TODAY)
    hours = tuple(
        OfficialKgupHour(start + index * HOUR, Decimal("1.000000")) for index in range(24)
    )
    with pytest.raises(EpiasError, match="epias_official_schedule_partial"):
        unit_evidence(
            OfficialKgupDay(
                UNIT.organization_id,
                UNIT.uevcb_id,
                TODAY,
                NOW,
                (),
                2,
                ("a" * 64, "b" * 64),
            ),
            unit,
            TODAY,
        )
    with pytest.raises(EpiasError, match="invalid_epias_pagination"):
        unit_evidence(
            OfficialKgupDay(UNIT.organization_id, UNIT.uevcb_id, TODAY, NOW, hours, 0, ()),
            unit,
            TODAY,
        )


def test_backed_off_unpublished_request_returns_none_without_upstream_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.official_acquisition import Acquisition, Scope
    from pyracast.metering.official_evidence import UnitIdentity

    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    _, _, provider, job = _job(monkeypatch, 1)
    provider.failure = "missing"
    assert not run_official_schedule_job(job.pk, now=NOW)
    resource = OfficialResource.objects.get(uevcb_eic=MOVED_UNIT.uevcb_eic)
    request = OfficialRequest.objects.get(resource=resource, target_date=TODAY)
    assert request.last_error == "unpublished_data"
    assert request.available_at == NOW + timedelta(minutes=30)

    called = False

    def unexpected() -> None:
        nonlocal called
        called = True
        raise AssertionError("backoff should avoid upstream calls")

    acquisition = Acquisition(Clock(NOW))
    result = acquisition.acquire(
        Scope.plan(resource, TODAY),
        "history",
        unexpected,
        UnitIdentity(MOVED_UNIT.organization_id, MOVED_UNIT.uevcb_id, MOVED_UNIT.uevcb_eic),
    )
    assert result is None
    assert not called
    assert acquisition.retry_at == request.available_at


def test_last_unit_can_unblock_a_correction_without_another_edition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant, provider, job = _job(monkeypatch, 0, 1)
    assert run_official_schedule_job(job.pk, now=NOW)

    def refresh(unit: OfficialScheduleUnitInput, at: datetime) -> bool:
        resource = OfficialResource.objects.get(uevcb_eic=unit.uevcb_eic)
        provider.retrieved_at = at
        request = demand(Scope.plan(resource, TODAY), at, "recheck", refresh=True)
        return run_official_publication(request.pk, client=provider, now=at)

    provider.values[UNIT.uevcb_id] = 5
    assert refresh(UNIT, NOW + HOUR)
    provider.failure = "schema"
    assert not refresh(MOVED_UNIT, NOW + 2 * HOUR)
    enqueue_official_schedule_jobs(NOW + 3 * HOUR)
    job.refresh_from_db()
    assert job.status == "succeeded"
    assert job.mapping.receipts.count() == 1
    count = OfficialEdition.objects.count()
    provider.failure = ""
    assert refresh(MOVED_UNIT, NOW + 4 * HOUR)
    assert OfficialEdition.objects.count() == count
    sent = list(provider.sent)
    later = NOW + 5 * HOUR
    enqueue_official_schedule_jobs(later)
    assert run_official_schedule_job(job.pk, now=later)
    assert provider.sent == sent
    assert job.mapping.receipts.count() == 2
    newest = job.mapping.receipts.latest("knowledge__sequence")
    assert sorted(newest.inputs.values_list("edition__edition_number", flat=True)) == [1, 2]
    assert not _planned(plant)
