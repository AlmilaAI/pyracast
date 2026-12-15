from collections import Counter
from dataclasses import replace
from datetime import date, timedelta
from typing import Any

import pytest
from django.apps import apps
from django.db import connection

from pyracast.epias import EpiasCall, EpiasClient, EpiasError, OfficialKgupDay
from pyracast.metering.models import OfficialScheduleJob, OfficialScheduleSnapshot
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
)
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.plants.models import Plant
from pyracast.platform_admin.official_schedule_catalog import ScheduleCatalogForm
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
