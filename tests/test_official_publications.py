from collections import Counter
from collections.abc import Iterator
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.apps import apps
from django.contrib.admin.models import LogEntry
from django.db import IntegrityError, connection, transaction

from pyracast.epias import (
    EpiasCall,
    EpiasClient,
    EpiasError,
    EpiasScheduleUnit,
    OfficialKgupDay,
    PlanPage,
    kgup_day_bounds,
)
from pyracast.errors import ConflictError, ForbiddenError
from pyracast.metering.market_controls import (
    recheck_official_incident,
    reopen_official_resource,
    stop_official_resource,
)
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
    OfficialScheduleSnapshot,
    OfficialSubscription,
)
from pyracast.metering.official_publication_runtime import (
    run_official_publication,
    seed_official_requests,
)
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
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.plants.models import Plant
from pyracast.platform_admin.official_schedule_catalog import ScheduleCatalogForm
from tests.support.concurrency import behind_open_transaction
from tests.support.domain import NOW, System
from tests.support.metering import connect
from tests.support.official_schedule_jobs import MOVED_UNIT, TODAY, UNIT, JobProvider, refused
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)
HOUR = timedelta(hours=1)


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
        pms: bool = False,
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
    monkeypatch: pytest.MonkeyPatch, *units: int
) -> tuple[System, Plant, Publications, OfficialScheduleJob]:
    system, plant = make_plant(monkeypatch)
    provider = Publications()
    monkeypatch.setattr("pyracast.metering.official_schedules.get_epias_client", lambda: provider)
    mapping = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=TODAY,
        ends_before=None,
        units=[provider.known_units[i] for i in units],
    )
    enqueue_official_schedule_jobs(NOW)
    return system, plant, provider, OfficialScheduleJob.objects.get(mapping=mapping)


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
    assert not collected
    job.refresh_from_db()
    assert job.last_error == "coherence_unproven"
    assert apps.get_model("metering", "OfficialEdition").objects.filter(product="plan").count() == 2


@pytest.mark.parametrize("mode", ["pages", "increase", "decrease"])
def test_multipage_and_multiunit_coherence_proof_and_unsupported_withholding(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    single = mode == "pages"
    _, _, provider, job = _job(monkeypatch, *((0,) if single else (0, 1)))
    if single:
        provider._page_size = 12
    else:
        provider.values[841] += 2 if mode == "increase" else -2
    assert not run_official_schedule_job(job.pk, now=NOW)
    assert not OfficialScheduleSnapshot.objects.exists()
    job.refresh_from_db()
    assert (job.status, job.last_error) == ("failed", "coherence_unproven")
    assert delivery_health(NOW).counts["official_schedule_incidents"] == 0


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


def test_private_capacity_refusal_alarms_only_that_plant_and_clears_on_projection_or_config_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, provider, job = _job(monkeypatch, 0)
    provider.values[841] = 2000
    assert not run_official_schedule_job(job.pk, now=NOW)
    assert delivery_health(NOW + HOUR).counts["market_response_changed"] == 0
    assert retry_missed_official_schedules(system.admin, plant.pk, now=NOW + 2 * DAY) == 1
    report = delivery_health(NOW + 2 * DAY)
    assert report.alarms["official_schedule_capacity_refused"] == 1
    assert report.counts["official_schedule_incidents"] == 0
    provider.values[841] = 4
    enqueue_official_schedule_jobs(NOW + 2 * DAY)
    later = OfficialScheduleJob.objects.get(target_date=TODAY + 2 * DAY)
    assert run_official_schedule_job(later.pk, now=NOW + 2 * DAY)
    assert delivery_health(NOW + 2 * DAY + HOUR).counts["official_schedule_capacity_refused"] == 0


def test_incident_durability_gap_separation_credential_recovery_and_check_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, provider, job = _job(monkeypatch, 1)
    provider.failure = "schema"
    assert not run_official_schedule_job(job.pk, now=NOW)
    assert delivery_health(NOW + 2 * DAY).alarms.get("official_schedule_incidents") == 1
    assert delivery_health(NOW + 2 * DAY).counts["market_response_changed"] == 0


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
    assert not run_official_schedule_job(job.pk, now=NOW)
    assert not OfficialScheduleSnapshot.objects.exists()
    shared = True
    provider.values[999] -= shift
    later = NOW + 2 * HOUR
    provider.retrieved_at = later
    if split == "units":
        assert retry_missed_official_schedules(system.admin, plant.pk, now=later) == 1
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
    assert snapshot.inputs.count() == (1 if split == "pages" else 2)
    assert {link.edition.provider_revision_token for link in snapshot.inputs.all()} == {"final"}
    assert sum(link.edition.page_count for link in snapshot.inputs.all()) == 2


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
    assert delivery_health(NOW).alarms["official_schedule_incidents"] == 1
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
    assert delivery_health(NOW + 2 * DAY).alarms["official_schedule_incidents"] == 1
    assert delivery_health(NOW + 2 * DAY).counts["stopped_official_schedule_incidents"] == 0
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
    assert delivery_health(NOW).alarms["official_schedule_incidents"] == 1
    provider.failure = ""
    at = NOW + 2 * DAY
    assert recheck_official_incident(incident.pk, actor=system.admin, now=at)
    check = OfficialRequest.objects.get(resource=resource, status="pending")
    assert run_official_publication(check.pk, client=provider, now=at)
    assert delivery_health(at).counts["official_schedule_incidents"] == 0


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
    resource = OfficialResource.objects.get()
    stop_official_resource(resource.pk, actor=system.admin, expected_revision=1, reason="Hold")
    assert recheck_official_incident(incident.pk, actor=system.admin, now=at)
    check = OfficialRequest.objects.get(product="plan", status="pending")
    provider.failure = ""
    assert run_official_publication(check.pk, client=provider, now=at)
    assert OfficialResource.objects.get().state == "stopped"
    assert OfficialIncident.objects.get().status == "resolved"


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
    assert delivery_health(NOW + 2 * DAY).counts["official_schedule_incidents"] == 1
    assert recheck_official_incident(incident.pk, actor=system.admin, now=NOW)
    request = OfficialRequest.objects.get(status="pending")
    assert not recheck_official_incident(incident.pk, actor=system.admin, now=NOW + HOUR)
    assert run_official_publication(request.pk, client=provider, now=NOW + HOUR)
    assert not recheck_official_incident(incident.pk, actor=system.admin, now=NOW + 2 * HOUR)
    assert delivery_health(NOW).counts["official_schedule_incidents"] == 0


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
    assert public.catalogue(scope, None) == public.catalogue(scope, None)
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
    link = OfficialInput.objects.select_related("snapshot", "edition").get()
    assert link.snapshot.mapping_id == current.pk
    assert link.uevcb_eic == link.edition.uevcb_eic == UNIT.uevcb_eic
    assert link.snapshot.target_date == link.edition.target_date == TODAY
    assert (link.edition.coherence_proof, link.edition.page_count) == ("single_page", 1)
    assert OfficialReceipt.objects.get(edition=link.edition).attempt.status == "succeeded"
    with pytest.raises(IntegrityError), transaction.atomic():
        OfficialInput.objects.filter(pk=link.pk).update(uevcb_id=999)


def test_a_lost_permit_releases_the_request_before_its_lease_expires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.official_acquisition import Scope, demand

    _, _, provider, job = _job(monkeypatch, 0)
    scope = Scope.plan(OfficialResource.objects.get(), TODAY)
    send = provider._data

    def lose_permit(*args: Any, **kwargs: Any) -> dict[str, object]:
        request = demand(scope, NOW, "daily")
        assert request.status == "running"
        MarketAccount.objects.update(lease_expires_at=NOW)
        retry = demand(scope, NOW, "daily")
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
