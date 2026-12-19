import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone, translation

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import (
    Membership,
    Tenant,
    UserLanguagePreference,
    WorkspaceRole,
)
from pyracast.background.deadlines import LEASE
from pyracast.background.retry_policy import PRODUCTION_IMPORT
from pyracast.forecasts.models import DispatcherPhase
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.background_admission import ready_production_imports
from pyracast.orchestration.delivery_health import (
    Window,
    check,
    delivery_health,
    listed,
)
from pyracast.orchestration.dispatcher import record_dispatch_phase
from pyracast.plants import production_import_jobs as import_jobs
from pyracast.plants import production_import_runtime as import_runtime
from pyracast.plants.models import Plant, ProductionImportJob
from pyracast.platform_admin.health import summarize_health
from pyracast.trash import trash_region
from pyracast.update_clock import QUIET_AFTER, QUIET_BEFORE
from tests.support.api import verified_admin
from tests.support.budgets import captured_statements
from tests.support.command_output import process_streams
from tests.support.delivery_health import answering_broker, recent_forecast
from tests.support.domain import System
from tests.support.plant_operations import add_capacity_row, make_plant
from tests.support.production_changes import edit, write
from tests.support.provisional_measurements import DAY

pytestmark = pytest.mark.django_db(transaction=True)

LAG = timedelta(minutes=5)
IMPORT_WAIT = QUIET_BEFORE + QUIET_AFTER + LEASE
MICRO = timedelta(microseconds=1)
ONE_DAY_CSV = b"Start,End,MW\n2026-11-01 12:00,2026-11-01 13:00,10\n"
TWO_CHUNK_CSV = (
    b"Start,End,MW\n2026-11-01 12:00,2026-11-01 13:00,10\n2026-11-09 12:00,2026-11-09 13:00,12\n"
)


class MutableClock:
    def __init__(self, initial: datetime) -> None:
        self.current = initial

    def __call__(self) -> datetime:
        return self.current

    def set(self, moment: datetime) -> None:
        self.current = moment


def _make_plant_at(
    monkeypatch: pytest.MonkeyPatch,
    clock: MutableClock,
    *,
    label: str,
    internal: bool = False,
) -> tuple[System, Plant]:
    saved = clock.current
    system, plant = make_plant(monkeypatch, label=label)
    recent_forecast(system, at=saved)
    if internal:
        Tenant.objects.filter(pk=system.tenant.pk).update(is_internal=True)
        system.tenant.refresh_from_db()
    clock.set(saved)
    monkeypatch.setattr(timezone, "now", clock)
    return system, plant


def _upload(
    system: System,
    plant: Plant,
    *,
    name: str = "history.csv",
    data: bytes = ONE_DAY_CSV,
) -> ProductionImportJob:
    created, _ = import_jobs.upload(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        SimpleUploadedFile(name, data),
    )
    assert isinstance(created, ProductionImportJob)
    return created


def _deliver(job_id: int, *, admit: Any = None) -> ProductionImportJob:
    import_runtime.deliver_production_import(
        job_id,
        admit_background=admit or (lambda *_: True),
        mark_served=lambda *_: None,
    )
    return ProductionImportJob.objects.get(pk=job_id)


def _claim(job_id: int) -> Any:
    return import_runtime.claim_import(
        job_id,
        admit_background=lambda *_: True,
        mark_served=lambda *_: None,
    )


def _confirm(system: System, plant: Plant, job: ProductionImportJob) -> ProductionImportJob:
    return import_jobs.review_action(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        job.pk,
        "confirm",
        {"review_version": job.review_version},
    )


def _exhaust_attempts(clock: MutableClock, job: ProductionImportJob) -> ProductionImportJob:
    start = clock.current
    token = _claim(job.pk)
    assert token is not None
    step = start
    for _ in range(PRODUCTION_IMPORT.max_attempts):
        step = step + LEASE + timedelta(seconds=1)
        clock.set(step)
        _claim(job.pk)
    job.refresh_from_db()
    assert job.status == "stopped"
    assert job.stop_reason == "attempts_exhausted"
    return job


def _mark_dispatched(at: datetime) -> None:
    for phase in DispatcherPhase.values:
        record_dispatch_phase(phase, at)


def _console(language: str) -> Client:
    client, user = verified_admin()
    UserLanguagePreference.objects.create(user=user, language=language)
    return client


def _broker_down(monkeypatch: pytest.MonkeyPatch) -> None:
    def unreachable() -> Any:
        raise ConnectionError("broker unavailable in test")

    monkeypatch.setattr("pyracast.background.broker.make_broker", unreachable)


def test_overdue_production_imports_respects_wait_quiet_window_and_eligibility(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    morning_upload = datetime(2026, 11, 15, 5, 31, tzinfo=UTC)
    clock = MutableClock(morning_upload)
    sys_up, plant_up = _make_plant_at(monkeypatch, clock, label="up")
    sys_rev, plant_rev = _make_plant_at(monkeypatch, clock, label="rev")
    sys_q, plant_q = _make_plant_at(monkeypatch, clock, label="queued")
    sys_yield, plant_yield = _make_plant_at(monkeypatch, clock, label="yield")
    sys_exp, plant_exp = _make_plant_at(monkeypatch, clock, label="expired-open")
    sys_trash, plant_trash = _make_plant_at(monkeypatch, clock, label="trashed")

    # Morning quiet-window upload: never alarms during 05:31 -> 06:10 quiet window.
    uploaded = _upload(sys_up, plant_up)
    for quiet_check in (
        datetime(2026, 11, 15, 5, 55, tzinfo=UTC),
        datetime(2026, 11, 15, 6, 10, tzinfo=UTC),
        morning_upload + IMPORT_WAIT + LAG,
    ):
        report = delivery_health(quiet_check, LAG)
        assert report.counts["overdue_production_imports"] == 0

    # Strict boundary: 1 microsecond past wait + lag alarms.
    just_overdue = morning_upload + IMPORT_WAIT + LAG + MICRO
    report = delivery_health(just_overdue, LAG)
    assert report.counts["overdue_production_imports"] == 1
    assert set(
        listed(check("overdue_production_imports"), Window(just_overdue, LAG)).values_list(
            "pk", flat=True
        )
    ) == {uploaded.pk}
    assert {uploaded.pk} <= set(ready_production_imports(just_overdue).values_list("pk", flat=True))

    # Review job waiting for hours stays silent.
    review_job = _upload(sys_rev, plant_rev)
    review_job = _deliver(review_job.pk)
    assert review_job.status == "review"

    # Confirmed queued job and chunk-yielded queued job.
    queued_job = _upload(sys_q, plant_q)
    queued_job = _deliver(queued_job.pk)
    queued_job = _confirm(sys_q, plant_q, queued_job)
    assert queued_job.status == "queued"

    yield_job = _upload(sys_yield, plant_yield, data=TWO_CHUNK_CSV)
    yield_job = _deliver(yield_job.pk)
    yield_job = _confirm(sys_yield, plant_yield, yield_job)
    calls = 0

    def admit_once(_job_id: int, _now: datetime) -> bool:
        nonlocal calls
        calls += 1
        return calls == 1

    yield_job = _deliver(yield_job.pk, admit=admit_once)
    assert yield_job.status == "queued"

    # Expired-but-unreaped job: uploaded 25 hours earlier, never reaped by retention.
    clock.set(morning_upload - timedelta(hours=25))
    expired_open = _upload(sys_exp, plant_exp)
    clock.set(morning_upload)

    # Trashed plant: excluded.
    check_at = morning_upload + timedelta(hours=3)
    _upload(sys_trash, plant_trash)
    trash_region(Member(sys_trash.member), sys_trash.tenant.pk, sys_trash.region.pk)

    report = delivery_health(check_at, LAG)
    expected_ids = {uploaded.pk, queued_job.pk, yield_job.pk}
    listed_ids = set(
        listed(check("overdue_production_imports"), Window(check_at, LAG)).values_list(
            "pk", flat=True
        )
    )
    assert report.counts["overdue_production_imports"] == len(expected_ids)
    assert listed_ids == expected_ids
    assert expired_open.pk not in listed_ids
    assert review_job.pk not in listed_ids
    assert listed_ids <= set(ready_production_imports(check_at).values_list("pk", flat=True))


def test_interrupted_production_imports_tracks_expired_leases_and_excludes_ineligible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start = datetime(2026, 11, 15, 10, 0, tzinfo=UTC)
    clock = MutableClock(start)
    sys_a, plant_a = _make_plant_at(monkeypatch, clock, label="analysing")
    sys_w, plant_w = _make_plant_at(monkeypatch, clock, label="writing")
    sys_exp, plant_exp = _make_plant_at(monkeypatch, clock, label="exp-lease")
    sys_fence, plant_fence = _make_plant_at(monkeypatch, clock, label="fenced-lease")

    analysing = _upload(sys_a, plant_a)
    assert _claim(analysing.pk) is not None
    analysing.refresh_from_db()
    assert analysing.status == "analysing"

    writing = _upload(sys_w, plant_w)
    writing = _deliver(writing.pk)
    writing = _confirm(sys_w, plant_w, writing)
    assert _claim(writing.pk) is not None
    writing.refresh_from_db()
    assert writing.status == "writing"

    # Before lease expiry: silent.
    before_expiry = start + LEASE - MICRO
    assert delivery_health(before_expiry, LAG).counts["interrupted_production_imports"] == 0

    # At exact lease expiry: both analysing and writing alarm.
    at_expiry = start + LEASE
    # Add an expired-but-unreaped leased job (uploaded 25h ago) and a leased job fenced by trashing
    # its plant. The product fences a job only in finish(..., fence=True), which ends it in the
    # same call.
    clock.set(start - timedelta(hours=25))
    expired_leased = _upload(sys_exp, plant_exp)
    assert _claim(expired_leased.pk) is not None
    fence_at = start + timedelta(seconds=1)
    clock.set(fence_at)
    fenced_leased = _upload(sys_fence, plant_fence)
    assert _claim(fenced_leased.pk) is not None
    trash_region(Member(sys_fence.member), sys_fence.tenant.pk, sys_fence.region.pk)
    fenced_leased.refresh_from_db()
    assert fenced_leased.status == "cancelled"
    assert fenced_leased.stop_reason == "trashed"
    assert fenced_leased.fenced_token is not None
    assert fenced_leased.fenced_until == fence_at + LEASE

    report = delivery_health(at_expiry, LAG)
    listed_ids = set(
        listed(check("interrupted_production_imports"), Window(at_expiry, LAG)).values_list(
            "pk", flat=True
        )
    )
    assert report.counts["interrupted_production_imports"] == 2
    assert report.counts["overdue_production_imports"] == 0
    assert report.counts["failed_production_imports"] == 0
    assert listed_ids == {analysing.pk, writing.pk}
    assert expired_leased.pk not in listed_ids
    for key in (
        "overdue_production_imports",
        "interrupted_production_imports",
        "failed_production_imports",
    ):
        assert fenced_leased.pk not in set(
            listed(check(key), Window(at_expiry, LAG)).values_list("pk", flat=True)
        )
    assert listed_ids <= set(ready_production_imports(at_expiry).values_list("pk", flat=True))


def test_failed_production_imports_tracks_exhausted_attempts_and_internal_separation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Upload at T0, exhaust attempts at T0 + 1h (so finish is 1h after upload).
    # At T0 + 24h + 30m, expires_at (T0 + 24h) has passed, while finished_at is still within 24h.
    t0 = datetime(2026, 11, 14, 12, 0, tzinfo=UTC)
    clock = MutableClock(t0)
    sys_fail, plant_fail = _make_plant_at(monkeypatch, clock, label="failed")
    sys_ok, plant_ok = _make_plant_at(monkeypatch, clock, label="ok")
    sys_ref, plant_ref = _make_plant_at(monkeypatch, clock, label="refused")
    sys_can, plant_can = _make_plant_at(monkeypatch, clock, label="cancelled")
    sys_exp, plant_exp = _make_plant_at(monkeypatch, clock, label="expired")
    sys_cap, plant_cap = _make_plant_at(monkeypatch, clock, label="capacity")
    sys_rev, plant_rev = _make_plant_at(monkeypatch, clock, label="revisions")
    sys_int_o, plant_int_o = _make_plant_at(monkeypatch, clock, label="int-over", internal=True)
    sys_int_i, plant_int_i = _make_plant_at(monkeypatch, clock, label="int-int", internal=True)
    sys_int_f, plant_int_f = _make_plant_at(monkeypatch, clock, label="int-fail", internal=True)

    failed = _upload(sys_fail, plant_fail)
    clock.set(t0 + timedelta(hours=1))
    failed = _exhaust_attempts(clock, failed)
    assert failed.finished_at is not None
    finished_at = failed.finished_at

    # Normal outcomes that must never alarm.
    succeeded = _upload(sys_ok, plant_ok)
    succeeded = _deliver(succeeded.pk)
    succeeded = _confirm(sys_ok, plant_ok, succeeded)
    succeeded = _deliver(succeeded.pk)
    assert succeeded.status == "succeeded"

    refused = _upload(sys_ref, plant_ref, data=b"not a valid csv")
    refused = _deliver(refused.pk)
    assert refused.status == "refused"

    cancelled = _upload(sys_can, plant_can)
    cancelled = import_jobs.review_action(
        Member(sys_can.member),
        sys_can.tenant.pk,
        sys_can.region.pk,
        plant_can.pk,
        cancelled.pk,
        "cancel",
        {},
    )
    assert cancelled.status == "cancelled"

    cap_job = _upload(sys_cap, plant_cap)
    response = add_capacity_row(
        sys_cap,
        plant_cap,
        first_day=clock.current.date().isoformat(),
        export_limit_mw=100,
        dc_capacity_mw=131,
    )
    assert response.status_code == 200, response.content
    assert _claim(cap_job.pk) is None
    cap_job.refresh_from_db()
    assert cap_job.status == "stopped"
    assert cap_job.stop_reason == "capacity_changed"

    rev_job = _upload(sys_rev, plant_rev)
    rev_job = _deliver(rev_job.pk)
    rev_job = _confirm(sys_rev, plant_rev, rev_job)
    start_day, _ = local_day_bounds(DAY, plant_rev.region.timezone)
    write(sys_rev, plant_rev, [edit(start_day + timedelta(hours=12), 15)])
    rev_job = _deliver(rev_job.pk)
    assert rev_job.status == "stopped"
    assert rev_job.stop_reason == "revisions_changed"

    exp_job = _upload(sys_exp, plant_exp)
    assert import_jobs.expire_abandoned_production_imports(exp_job.expires_at, 10) == 1
    exp_job.refresh_from_db()
    assert exp_job.status == "expired"

    # Internal-workspace overdue, interrupted, and failed imports.
    check_boundary = finished_at + timedelta(hours=24)
    assert failed.expires_at <= check_boundary
    clock.set(check_boundary - timedelta(hours=2))
    _upload(sys_int_o, plant_int_o)
    int_interrupted = _upload(sys_int_i, plant_int_i)
    assert _claim(int_interrupted.pk) is not None
    int_failed = _upload(sys_int_f, plant_int_f)
    _exhaust_attempts(clock, int_failed)

    # At exact 24h after finished_at (and past expires_at): ordinary failed still counts = 1.
    report = delivery_health(check_boundary, LAG)
    assert report.counts["failed_production_imports"] == 1
    assert report.counts["overdue_production_imports"] == 0
    assert report.counts["interrupted_production_imports"] == 0
    assert report.internal_counts["overdue_production_imports"] == 1
    assert report.internal_counts["interrupted_production_imports"] == 1
    assert report.internal_counts["failed_production_imports"] == 1
    assert "overdue_production_imports" not in report.alarms
    assert "interrupted_production_imports" not in report.alarms
    assert report.alarms["failed_production_imports"] == 1
    assert set(
        listed(check("failed_production_imports"), Window(check_boundary, LAG)).values_list(
            "pk", flat=True
        )
    ) == {failed.pk}

    # 1 microsecond past the 24h finish window: drops to 0.
    after_window = check_boundary + MICRO
    after_report = delivery_health(after_window, LAG)
    assert after_report.counts["failed_production_imports"] == 0
    assert "failed_production_imports" not in after_report.alarms


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_delivery_health_sql_budget_and_no_binary_column_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t0 = datetime(2026, 11, 15, 8, 0, tzinfo=UTC)
    clock = MutableClock(t0)
    sys_o, plant_o = _make_plant_at(monkeypatch, clock, label="sql-over")
    sys_i, plant_i = _make_plant_at(monkeypatch, clock, label="sql-int")
    sys_f, plant_f = _make_plant_at(monkeypatch, clock, label="sql-fail")
    sys_io, plant_io = _make_plant_at(monkeypatch, clock, label="sql-io", internal=True)
    sys_ii, plant_ii = _make_plant_at(monkeypatch, clock, label="sql-ii", internal=True)
    sys_if, plant_if = _make_plant_at(monkeypatch, clock, label="sql-if", internal=True)

    _upload(sys_o, plant_o)
    _upload(sys_io, plant_io)
    interrupted = _upload(sys_i, plant_i)
    assert _claim(interrupted.pk) is not None
    int_interrupted = _upload(sys_ii, plant_ii)
    assert _claim(int_interrupted.pk) is not None
    failed = _upload(sys_f, plant_f)
    _exhaust_attempts(clock, failed)
    clock.set(t0)
    int_failed = _upload(sys_if, plant_if)
    _exhaust_attempts(clock, int_failed)

    check_at = t0 + timedelta(hours=3)
    clock.set(check_at)
    _mark_dispatched(check_at)

    with CaptureQueriesContext(connection) as queries:
        report = delivery_health(check_at, LAG)

    assert report.counts["overdue_production_imports"] == 1
    assert report.counts["interrupted_production_imports"] == 1
    assert report.counts["failed_production_imports"] == 1
    assert report.internal_counts["overdue_production_imports"] == 1
    assert report.internal_counts["interrupted_production_imports"] == 1
    assert report.internal_counts["failed_production_imports"] == 1
    assert report.healthy is False
    assert len(queries) <= 12
    union_queries = [q["sql"] for q in queries if "UNION ALL" in q["sql"]]
    assert len(union_queries) == 1
    for query in queries:
        lower = query["sql"].lower()
        assert "file_bytes" not in lower
        assert "refused_csv_gz" not in lower

    monkeypatch.setattr(
        "pyracast.orchestration.management.commands.check_delivery_health.timezone.now",
        lambda: check_at,
    )
    answering_broker(monkeypatch)
    with (
        captured_statements() as statements,
        process_streams() as (output, _),
        pytest.raises(CommandError),
    ):
        call_command("check_delivery_health")
    assert len(statements) <= 16
    payload = json.loads(output.getvalue())
    assert payload["overdue_production_imports"] == 1
    assert payload["interrupted_production_imports"] == 1
    assert payload["failed_production_imports"] == 1
    assert payload["internal"]["overdue_production_imports"] == 1
    assert payload["internal"]["interrupted_production_imports"] == 1
    assert payload["internal"]["failed_production_imports"] == 1


def test_console_presentation_operations_drilldown_and_zero_filename_disclosure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t0 = datetime(2026, 11, 14, 12, 0, tzinfo=UTC)
    clock = MutableClock(t0)
    sys_f, plant_f = _make_plant_at(monkeypatch, clock, label="ui-fail")
    sys_o, plant_o = _make_plant_at(monkeypatch, clock, label="ui-over")
    sys_i, plant_i = _make_plant_at(monkeypatch, clock, label="ui-int")
    sys_r, plant_r = _make_plant_at(monkeypatch, clock, label="ui-rev")
    sys_if, plant_if = _make_plant_at(monkeypatch, clock, label="ui-int-fail", internal=True)

    uploaded_file_name = "secret-plant-2026.csv"
    failed = _upload(sys_f, plant_f, name=uploaded_file_name)
    clock.set(t0 + timedelta(hours=2))
    failed = _exhaust_attempts(clock, failed)

    # Check at T0 + 25h: failed is past expires_at (T0 + 24h) but within 24h of finished_at.
    check_at = t0 + timedelta(hours=25)
    assert failed.expires_at <= check_at

    clock.set(check_at - timedelta(hours=2))
    overdue = _upload(sys_o, plant_o, name="secret-overdue.csv")
    interrupted = _upload(sys_i, plant_i, name="secret-interrupted.csv")
    assert _claim(interrupted.pk) is not None
    review_job = _upload(sys_r, plant_r, name="secret-review.csv")
    review_job = _deliver(review_job.pk)
    assert review_job.status == "review"
    int_failed = _upload(sys_if, plant_if, name="secret-internal.csv")
    _exhaust_attempts(clock, int_failed)

    clock.set(check_at)
    _mark_dispatched(check_at)
    _broker_down(monkeypatch)

    report = delivery_health(check_at, LAG)
    assert uploaded_file_name not in json.dumps(report.as_json())

    with timezone.override(UTC):
        summary = summarize_health(report)
    by_key = {item.key: item for item in summary.checks}
    assert {
        "overdue_production_imports",
        "interrupted_production_imports",
        "failed_production_imports",
    } <= set(by_key)
    assert by_key["failed_production_imports"].recent is False

    expected_text = {
        "en": {
            "overdue_label": "Delayed production imports",
            "overdue_help": (
                "A production file import has not started after the background wait. "
                "Check the dispatcher and worker."
            ),
            "interrupted_label": "Interrupted production imports",
            "failed_label": "Failed production imports",
            "failed_help": (
                "A production file import stopped in the last 24 hours after exhausting "
                "its attempts. Review the plant and worker logs."
            ),
            "action_label": "Review production imports",
            "heading": "Production imports",
            "status_review": "Awaiting confirmation",
            "status_stopped": "Stopped",
            "reason_exhausted": "Attempts exhausted",
            "forbidden_recent": "Scheduled in the last 24 hours",
        },
        "tr": {
            "overdue_label": "Geciken üretim içe aktarmalar\u0131",
            "overdue_help": (
                "Bir üretim dosyas\u0131 içe aktarmas\u0131 arka plan beklemesinden sonra "
                "başlamad\u0131. Dağ\u0131t\u0131c\u0131y\u0131 ve işçiyi denetleyin."
            ),
            "interrupted_label": "Kesintiye uğrayan üretim içe aktarmalar\u0131",
            "failed_label": "Başar\u0131s\u0131z üretim içe aktarmalar\u0131",
            "failed_help": (
                "Bir üretim dosyas\u0131 içe aktarmas\u0131 son 24 saatte deneme "
                "s\u0131n\u0131r\u0131na ulaşarak durdu. Santrali ve işçi günlüklerini inceleyin."
            ),
            "action_label": "Üretim içe aktarmalar\u0131n\u0131 incele",
            "heading": "Üretim içe aktarmalar\u0131",
            "status_review": "Onay bekliyor",
            "status_stopped": "Durduruldu",
            "reason_exhausted": "Deneme s\u0131n\u0131r\u0131na ulaş\u0131ld\u0131",
            "forbidden_recent": "Son 24 saat için planlanan",
        },
    }

    plant_url = reverse(
        "admin:workspace_plant", args=(sys_f.region.pk,), fragment="production-data-title"
    )
    for language, text in expected_text.items():
        client = _console(language)

        overview = client.get("/admin/")
        assert overview.status_code == 200
        overview_html = overview.content.decode()
        assert text["overdue_label"] in overview_html
        assert text["overdue_help"] in overview_html
        assert text["interrupted_label"] in overview_html
        assert text["failed_label"] in overview_html
        assert text["failed_help"] in overview_html
        assert text["action_label"] in overview_html
        assert text["forbidden_recent"] not in overview_html
        assert uploaded_file_name not in overview_html

        for key in (
            "overdue_production_imports",
            "interrupted_production_imports",
            "failed_production_imports",
        ):
            expected_url = f"/admin/operations/?issue={key}#production_imports-title"
            assert expected_url in overview_html

        unfiltered = client.get("/admin/operations/")
        assert unfiltered.status_code == 200
        unfiltered_html = unfiltered.content.decode()
        assert text["heading"] in unfiltered_html
        assert uploaded_file_name not in unfiltered_html
        assert "secret-overdue.csv" not in unfiltered_html
        assert "secret-interrupted.csv" not in unfiltered_html
        assert "secret-review.csv" not in unfiltered_html
        assert "secret-internal.csv" not in unfiltered_html
        unfiltered_rows = {row["id"]: row for row in unfiltered.context["production_imports"]}
        with translation.override(language):
            assert str(unfiltered_rows[review_job.pk]["status_label"]) == text["status_review"]
        assert text["status_review"] in unfiltered_html
        internal_keys = {item.key for item in unfiltered.context["internal_checks"]}
        assert "failed_production_imports" in internal_keys

        filtered = client.get("/admin/operations/?issue=failed_production_imports")
        assert filtered.status_code == 200
        filtered_html = filtered.content.decode()
        assert filtered.context["health_filter"].key == "failed_production_imports"
        assert filtered.context["show_production_imports"] is True
        assert filtered.context["show_collections"] is False
        assert filtered.context["show_metering"] is False
        assert filtered.context["show_calibrations"] is False
        assert filtered.context["show_deliveries"] is False
        rows = filtered.context["production_imports"]
        assert [row["id"] for row in rows] == [failed.pk]
        assert rows[0]["review_url"] == plant_url
        assert "file_name" not in rows[0]
        assert "actor" not in rows[0]
        assert plant_url in filtered_html
        assert text["status_stopped"] in filtered_html
        assert text["reason_exhausted"] in filtered_html
        assert uploaded_file_name not in filtered_html

        overdue_page = client.get("/admin/operations/?issue=overdue_production_imports")
        assert overdue_page.status_code == 200
        assert [row["id"] for row in overdue_page.context["production_imports"]] == [overdue.pk]

        interrupted_page = client.get("/admin/operations/?issue=interrupted_production_imports")
        assert interrupted_page.status_code == 200
        assert [row["id"] for row in interrupted_page.context["production_imports"]] == [
            interrupted.pk
        ]


def test_operations_import_views_refuse_anonymous_and_workspace_members(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t0 = datetime(2026, 11, 15, 10, 0, tzinfo=UTC)
    clock = MutableClock(t0)
    system, plant = _make_plant_at(monkeypatch, clock, label="access")
    failed = _upload(system, plant)
    failed = _exhaust_attempts(clock, failed)
    check_at = clock.current + timedelta(minutes=5)
    clock.set(check_at)
    _mark_dispatched(check_at)
    _broker_down(monkeypatch)

    viewer = User.objects.create_user(username="viewer-import-health")
    Membership.objects.create(tenant=system.tenant, user=viewer, role=WorkspaceRole.VIEWER)

    urls = (
        "/admin/operations/",
        "/admin/operations/?issue=failed_production_imports",
        "/admin/operations/?issue=overdue_production_imports",
        "/admin/operations/?issue=interrupted_production_imports",
    )

    anonymous = Client()
    workspace_admin = Client()
    workspace_admin.force_login(system.member)
    workspace_viewer = Client()
    workspace_viewer.force_login(viewer)

    for client in (anonymous, workspace_admin, workspace_viewer):
        for url in urls:
            response = client.get(url)
            assert response.status_code == 302, (url, response.status_code)
            assert response["Location"].startswith(reverse("admin:login"))

    admin_client = _console("en")
    response = admin_client.get("/admin/operations/?issue=failed_production_imports")
    assert response.status_code == 200
    assert response.context["health_filter"].key == "failed_production_imports"
    assert [row["id"] for row in response.context["production_imports"]] == [failed.pk]
