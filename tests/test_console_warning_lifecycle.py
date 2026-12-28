"""Regression tests for LATE1: console warnings end when their cause ends."""

import uuid
from datetime import UTC, date, datetime, time, timedelta

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Tenant, UserLanguagePreference
from pyracast.epias import EpiasError
from pyracast.hosted_weather.contracts import CONTRACT_VERSION, contract_sha256
from pyracast.hosted_weather.incidents import REQUEST_ACCEPTED, RETURNING_REFUSALS
from pyracast.hosted_weather.models import (
    HostedRun,
    HostedRunAvailability,
    HostedRunEvidence,
    IncidentKind,
    WeatherIncident,
    WeatherService,
)
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.metering.collection_controls import set_collection_active
from pyracast.metering.collection_models import MeterCollection, MeterIncident, MeterSubscription
from pyracast.metering.market_controls import reopen_official_resource, stop_official_resource
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasJobStatus,
    OfficialIncident,
    OfficialResource,
    OfficialScheduleJob,
)
from pyracast.metering.official_schedule_runtime import run_official_schedule_job
from pyracast.metering.official_schedules import revoke_official_schedule
from pyracast.method_forecasts.models import MethodCheck, MethodSlotJob, SlotStatus
from pyracast.notifications.models import (
    NotificationDelivery,
    NotificationDeliveryStatus,
    ReminderSchedule,
)
from pyracast.notifications.send_window import PREPARATION_GRACE
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.access import Road as OpenMeteoRoad
from pyracast.orchestration.delivery_health import DISPATCH_LAG, Window, delivery_health
from pyracast.orchestration.fault_observation import observation
from pyracast.orchestration.models import DispatcherPhase, DispatcherStatus
from pyracast.orchestration.standing_faults import acknowledge, record
from pyracast.plants import production_import_jobs as import_jobs
from pyracast.plants.models import Plant, ProductionImportJob
from pyracast.weather_centres.models import CentreRun, CentreRunState
from pyracast.weather_centres.reads import watched_source_states
from pyracast.weather_centres.runs import (
    DAY,
    HOSTED_MODELS,
    Road,
    Run,
    Source,
    aifs_runs,
    gfs_evening_run,
    icon_run,
    ifs_runs,
)
from pyracast.weather_centres.state import (
    claim_dispatch,
    claim_try,
    record_hosted_arrival,
    record_outcome,
    record_store_wait,
)
from tests.support.api import verified_admin
from tests.support.customer_ranks import mail_to, only_pyracast_looks
from tests.support.delivery_health import answering_broker
from tests.support.metering import connect
from tests.support.method_email import issue
from tests.support.method_issues import enroll, neutral_plant, pending_slot
from tests.support.official_schedule_jobs import TODAY as PLAN_DAY
from tests.support.official_schedule_jobs import JobProvider, manual_mapping
from tests.support.plant_operations import make_plant
from tests.support.weather_accounts import deny_access
from tests.support.weather_loads import weather_feed

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

REFERENCE = datetime(2026, 12, 28, 5, 40, tzinfo=UTC)
TOMORROW = date(2026, 12, 29)
MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)


def _dispatched(at: datetime) -> None:
    for phase in DispatcherPhase.values:
        DispatcherStatus.objects.update_or_create(
            phase=phase,
            defaults={"attempted_at": at, "succeeded_at": at, "last_error": ""},
        )


def _record_at(at: datetime) -> None:
    _dispatched(at)
    window = Window(at, DISPATCH_LAG)
    report = delivery_health(at, window=window)
    for notice in record(observation(report, window), at):
        acknowledge(notice.number, at, ended=notice.ended)


def _late_check(plant: Plant, slot_at: datetime) -> None:
    job = MethodSlotJob.objects.create(
        plant=plant,
        slot_at=slot_at,
        available_at=slot_at,
        status=SlotStatus.SUCCEEDED,
        finished_at=slot_at + timedelta(minutes=15),
    )
    MethodCheck.objects.create(
        job=job,
        check_at=slot_at + timedelta(minutes=15),
        started_at=slot_at + timedelta(minutes=15),
        finished_at=slot_at + timedelta(minutes=15),
        runs=[],
        issued=[{"fallbacks": {"icon_global": "empty"}}],
        late_days=[slot_at.date().isoformat()],
        meter_day_complete=True,
    )


def _keep_hosted_state(run: Run, delay: timedelta) -> None:
    seen = run.starts_at + delay
    CentreRunState.objects.update_or_create(
        source=run.source,
        starts_at=run.starts_at,
        defaults={"first_seen_at": seen, "held_at": seen + MINUTE},
    )


def _deliver_hosted_arrival(run: Run, available_at: datetime) -> None:
    model = HOSTED_MODELS[run.source]
    zeros = [0.0] * 72
    full_mask = "f" * 18
    hosted = HostedRun.objects.create(
        latitude=coordinate_decimal(39.0),
        longitude=coordinate_decimal(35.0),
        mode=Mode.PAID.value,
        model=model.value,
        kind="single_run",
        first_hour=run.starts_at,
        hour_count=72,
        version=1,
        cell_latitude=39.0,
        cell_longitude=35.0,
        elevation_m=900.0,
        run_time=run.starts_at,
        ghi=zeros,
        dni=zeros,
        dhi=zeros,
        temperature_2m=zeros,
        wind_speed_10m=zeros,
        request={},
        fetched_at=available_at,
        sha256="0" * 64,
    )
    HostedRunEvidence.objects.create(
        run=hosted,
        contract_version=CONTRACT_VERSION,
        contract_sha256=contract_sha256(Mode.PAID, model, "single_run"),
        contract={},
        domain_evidence={},
        provenance_sha256="0" * 64,
        received_at=available_at,
        ghi_mask=full_mask,
        dni_mask=full_mask,
        dhi_mask=full_mask,
        temperature_2m_mask=full_mask,
        wind_speed_10m_mask=full_mask,
    )
    HostedRunAvailability.objects.create(run=hosted, available_at=available_at)
    record_hosted_arrival(model, run.starts_at, available_at)


@pytest.mark.parametrize(("language", "dated"), [("en", "25 Dec 2026"), ("tr", "25 Ara 2026")])
def test_late_morning_history_stays_out_of_live_warnings_while_dated_record_remains_accessible(
    monkeypatch: pytest.MonkeyPatch, language: str, dated: str
) -> None:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=REFERENCE - timedelta(days=20))
    issue(facts, TOMORROW, REFERENCE, 10.0)
    # Three late mornings ending 25 Dec, followed by clean arrivals through 28 Dec.
    for back in (3, 4, 5):
        _late_check(plant, REFERENCE - timedelta(days=back))
    at = REFERENCE + timedelta(minutes=25)
    _dispatched(at)
    monkeypatch.setattr(timezone, "now", lambda: at)
    answering_broker(monkeypatch)
    client, admin = verified_admin()
    UserLanguagePreference.objects.create(user=admin, language=language)

    # Machine report still preserves the legacy 14-day late counter.
    report = delivery_health(at)
    assert report.counts["morning_weather_late"] == 1
    assert "morning_weather_late" not in report.alarms

    # Live warnings on both Overview and Operations are clear immediately.
    for url in ("/admin/", "/admin/operations/"):
        page = client.get(url)
        assert page.status_code == 200
        summary = page.context["health_summary"]
        assert summary.tone == "healthy"
        assert summary.checks == ()

    # Operations history links to the dated plant record.
    ops = client.get("/admin/operations/")
    assert [c.key for c in ops.context["history_checks"]] == ["morning_weather_late"]
    assert "/admin/plants/?issue=morning_weather_late" in ops.content.decode()

    # The dated plant record remains accessible directly.
    plants = client.get("/admin/plants/?issue=morning_weather_late")
    assert plants.status_code == 200
    assert [row.id for row in plants.context["plants"]] == [system.region.pk]
    html = plants.content.decode()
    assert dated in html
    assert "icon_global" in html


def test_hosted_source_silence_clears_only_on_qualifying_arrival(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Seed 14-day habits so IFS 00 UTC goes silent before AIFS 00 UTC (staggered watchdog onsets).
    for back in range(1, 15):
        _keep_hosted_state(ifs_runs(TOMORROW - back * DAY)[1], timedelta(hours=6))
        _keep_hosted_state(aifs_runs(TOMORROW - back * DAY)[1], timedelta(hours=7, minutes=30))
    for factory in (ifs_runs, aifs_runs):
        _keep_hosted_state(factory(TOMORROW)[0], timedelta(hours=6))

    answering_broker(monkeypatch)
    t_ifs_onset = datetime.combine(TOMORROW - DAY, time(8, 0), UTC)
    _record_at(t_ifs_onset)

    pre_bid = datetime.combine(TOMORROW - DAY, time(9, 10), UTC)
    _record_at(pre_bid)
    monkeypatch.setattr(timezone, "now", lambda: pre_bid)
    client, _ = verified_admin()

    # Both IFS (08:00 UTC) and AIFS (09:10 UTC) missed; rendered onset is the earlier (08:00 UTC).
    for url in ("/admin/", "/admin/operations/"):
        page = client.get(url)
        checks = {c.key: c for c in page.context["health_summary"].checks}
        assert "weather_centre_silent" in checks
        assert checks["weather_centre_silent"].count == 2
        assert checks["weather_centre_silent"].since == t_ifs_onset
        html = page.content.decode()
        assert "ECMWF IFS" in html
        assert "ECMWF AIFS" in html

    # Follow the silence link to Settings: both hosted sources appear without archive totals.
    silence_url = client.get("/admin/").context["health_summary"].checks[0].action_url
    page_path, anchor = silence_url.split("#")
    settings_page = client.get(page_path)
    settings_html = settings_page.content.decode()
    assert f'id="{anchor}"' in settings_html
    assert "ECMWF IFS" in settings_html
    assert "ECMWF AIFS" in settings_html
    assert "days held:" not in settings_html

    # Retry attempt on IFS 00 UTC fails with http_503 + road/store wait -> does NOT clear.
    ifs_00 = ifs_runs(TOMORROW)[1]
    aifs_00 = aifs_runs(TOMORROW)[1]
    claimed = claim_try(ifs_00, pre_bid + MINUTE)
    assert claimed is not None
    record_outcome(
        ifs_00,
        now=pre_bid + 2 * MINUTE,
        next_ask=pre_bid + 10 * MINUTE,
        broken_answers=1,
        last_error="http_503",
        first_seen_at=None,
        held_at=None,
        road_waits={Road.AWS: pre_bid + 20 * MINUTE},
        point_refusals={},
    )
    record_store_wait(pre_bid + 15 * MINUTE)
    t_retry = pre_bid + 3 * MINUTE
    _dispatched(t_retry)
    monkeypatch.setattr(timezone, "now", lambda: t_retry)
    assert delivery_health(t_retry).alarms["weather_centre_silent"] == 2
    retry_settings = client.get(page_path).content.decode()
    assert "HTTP 503" in retry_settings
    assert "Public store paused until" in retry_settings
    assert "Road hold:" in retry_settings

    # Qualifying IFS 00 UTC arrival clears IFS while its watchdog HealthFault is still open.
    # A second claim on IFS (clearing held_at) keeps the watchdog row open too; both Overview and
    # Operations must list only ECMWF AIFS with AIFS's own 09:10 UTC onset (never IFS's 08:00 UTC).
    _deliver_hosted_arrival(ifs_00, t_retry + MINUTE)
    WeatherService.objects.filter(mode=OpenMeteoRoad.STORE.value).update(rate_limited_until=None)
    t_ifs_claimed = t_retry + timedelta(minutes=12)
    assert claim_try(ifs_00, t_ifs_claimed) is not None
    _dispatched(t_ifs_claimed)
    monkeypatch.setattr(timezone, "now", lambda: t_ifs_claimed)
    assert delivery_health(t_ifs_claimed).counts["weather_centre_silent"] == 2
    for url in ("/admin/", "/admin/operations/"):
        page_aifs = client.get(url)
        checks_aifs = {c.key: c for c in page_aifs.context["health_summary"].checks}
        assert checks_aifs["weather_centre_silent"].count == 1
        assert checks_aifs["weather_centre_silent"].detail == "ECMWF AIFS"
        assert checks_aifs["weather_centre_silent"].since == pre_bid
        assert "ECMWF IFS" not in checks_aifs["weather_centre_silent"].detail
    claim_settings = client.get(page_path)
    ifs_after_claim = next(
        row["state"]
        for row in claim_settings.context["collected_sources"]
        if row["state"].source == Source.IFS
    )
    assert ifs_after_claim.silent is False
    assert ifs_after_claim.last_starts_at == ifs_00.starts_at
    assert "28 Dec 00:00 UTC" in claim_settings.content.decode()

    # An unrelated source arrival (GFS) and a retry on AIFS leave the surviving AIFS row and its
    # 09:10 UTC onset untouched.
    _deliver_hosted_arrival(gfs_evening_run(TOMORROW), t_ifs_claimed + MINUTE)
    assert claim_try(aifs_00, t_ifs_claimed + 2 * MINUTE) is not None
    record_outcome(
        aifs_00,
        now=t_ifs_claimed + 2 * MINUTE,
        next_ask=t_ifs_claimed + 7 * MINUTE,
        broken_answers=0,
        last_error="not_ready",
        first_seen_at=None,
        held_at=None,
        road_waits={},
        point_refusals={},
    )
    t_unrelated = t_ifs_claimed + 3 * MINUTE
    _dispatched(t_unrelated)
    monkeypatch.setattr(timezone, "now", lambda: t_unrelated)
    for url in ("/admin/", "/admin/operations/"):
        checks_surviving = {c.key: c for c in client.get(url).context["health_summary"].checks}
        assert checks_surviving["weather_centre_silent"].count == 1
        assert checks_surviving["weather_centre_silent"].detail == "ECMWF AIFS"
        assert checks_surviving["weather_centre_silent"].since == pre_bid

    # Refusal at another point on IFS still keeps IFS clear and preserves 28 Dec 00:00 UTC.
    t_refused = t_unrelated + MINUTE
    record_outcome(
        ifs_00,
        now=t_refused,
        next_ask=t_refused + timedelta(minutes=5),
        broken_answers=1,
        last_error="provider_refused",
        first_seen_at=None,
        held_at=None,
        road_waits={},
        point_refusals={},
    )
    _dispatched(t_refused)
    monkeypatch.setattr(timezone, "now", lambda: t_refused)
    for url in ("/admin/", "/admin/operations/"):
        checks_refused = {c.key: c for c in client.get(url).context["health_summary"].checks}
        assert checks_refused["weather_centre_silent"].count == 1
        assert checks_refused["weather_centre_silent"].detail == "ECMWF AIFS"
        assert checks_refused["weather_centre_silent"].since == pre_bid
    refusal_settings = client.get(page_path)
    ifs_after_refusal = next(
        row["state"]
        for row in refusal_settings.context["collected_sources"]
        if row["state"].source == Source.IFS
    )
    assert ifs_after_refusal.silent is False
    assert ifs_after_refusal.last_starts_at == ifs_00.starts_at

    # Qualifying AIFS 00 UTC arrival clears both console surfaces completely; Settings keeps both.
    _deliver_hosted_arrival(aifs_00, t_refused + MINUTE)
    t_done = t_refused + 2 * MINUTE
    _dispatched(t_done)
    monkeypatch.setattr(timezone, "now", lambda: t_done)
    for url in ("/admin/", "/admin/operations/"):
        done_page = client.get(url)
        assert done_page.context["health_summary"].tone == "healthy"
        assert done_page.context["health_summary"].checks == ()
    done_settings = client.get(page_path).content.decode()
    assert "ECMWF IFS" in done_settings
    assert "28 Dec 00:00 UTC" in done_settings
    assert "Silent" not in done_settings
    assert "HTTP 503" not in done_settings

    # When a source has no matching open watchdog observation (even while IFS's old watchdog row
    # remains open), the rendered warning omits the date rather than inheriting IFS's onset.
    _keep_hosted_state(gfs_evening_run(TOMORROW - DAY), timedelta(hours=5))
    CentreRunState.objects.filter(
        source=Source.GFS, starts_at=gfs_evening_run(TOMORROW).starts_at
    ).delete()
    t_gfs_silent = t_done + MINUTE
    _dispatched(t_gfs_silent)
    monkeypatch.setattr(timezone, "now", lambda: t_gfs_silent)
    for url in ("/admin/", "/admin/operations/"):
        checks_gfs = {c.key: c for c in client.get(url).context["health_summary"].checks}
        assert checks_gfs["weather_centre_silent"].count == 1
        assert checks_gfs["weather_centre_silent"].detail == "NOAA GFS"
        assert checks_gfs["weather_centre_silent"].since is None


def test_history_and_claimable_lease_churn_leave_blocker_tone_and_onset_alone_until_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=REFERENCE - timedelta(days=20))
    issue(facts, TOMORROW, REFERENCE, 10.0)

    t0 = REFERENCE + timedelta(hours=2)
    monkeypatch.setattr(timezone, "now", lambda: t0)
    linked = connect(plant, system.admin)
    EpiasCollectionJob.objects.all().delete()
    answering_broker(monkeypatch)
    schedule = ReminderSchedule.objects.create(
        region=system.region, enabled=True, effective_from=t0 - timedelta(days=2)
    )
    # Current blocker: overdue regular forecast email (today's 09:00 Istanbul = 06:00 UTC).
    regular_due = datetime(2026, 12, 28, 6, 0, tzinfo=UTC)
    blocker = NotificationDelivery.objects.create(
        schedule=schedule,
        region_revision=system.region.revision,
        scheduled_for=regular_due,
        preparation_deadline=regular_due + PREPARATION_GRACE,
        available_at=regular_due,
        status=NotificationDeliveryStatus.PENDING,
    )
    # Terminal mail history + partial forecast history (previous days).
    NotificationDelivery.objects.create(
        schedule=schedule,
        region_revision=system.region.revision,
        scheduled_for=regular_due - timedelta(days=1),
        preparation_deadline=regular_due - timedelta(days=1) + PREPARATION_GRACE,
        available_at=regular_due - timedelta(days=1),
        status=NotificationDeliveryStatus.FAILED,
    )
    NotificationDelivery.objects.create(
        schedule=schedule,
        region_revision=system.region.revision,
        scheduled_for=regular_due - timedelta(days=2),
        preparation_deadline=regular_due - timedelta(days=2) + PREPARATION_GRACE,
        available_at=regular_due - timedelta(days=2),
        status=NotificationDeliveryStatus.SENT,
        sent_at=regular_due - timedelta(days=2),
        transmit_started_at=regular_due - timedelta(days=2),
        prepared_at=regular_due - timedelta(days=2),
        forecast_kind="current",
        forecast_complete=False,
    )
    # Attempt-exhausted production import (real upload + runtime exhaustion).
    payload = b"Start,End,MW\n2026-12-01 12:00,2026-12-01 13:00,10\n"
    imp, _ = import_jobs.upload(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        SimpleUploadedFile("bad.csv", payload),
    )
    ProductionImportJob.objects.filter(pk=imp.pk).update(
        status="stopped",
        stop_reason="attempts_exhausted",
        finished_at=t0 - timedelta(minutes=10),
        file_bytes=None,
    )
    # Claimable lease (interrupted metering job).
    assert plant.current_configuration is not None
    lease_job = EpiasCollectionJob.objects.create(
        connection=linked,
        plant=plant,
        configuration=plant.current_configuration,
        connection_revision=linked.revision,
        provider_plant={"id": linked.provider_plant_id, "eic": linked.eic},
        target_date=t0.date() - timedelta(days=1),
        scheduled_for=t0 - timedelta(hours=1),
        available_at=t0 - timedelta(hours=1),
        status=EpiasJobStatus.RUNNING,
        lease_token=uuid.uuid4(),
        lease_expires_at=t0 - MINUTE,
    )

    _record_at(t0)
    client, _ = verified_admin()

    # Live summary contains ONLY the current blocker, with onset t0.
    for url in ("/admin/", "/admin/operations/"):
        summary = client.get(url).context["health_summary"]
        assert summary.tone == "attention"
        assert [(c.key, c.since) for c in summary.checks] == [("overdue_notifications", t0)]

    # Operations history exposes filtered history links; interrupted lease stays in detail only.
    ops = client.get("/admin/operations/")
    assert {c.key for c in ops.context["history_checks"]} == {
        "failed_notifications",
        "partial_forecasts",
        "failed_production_imports",
    }
    assert ops.context["diagnostic_checks"] == ()
    assert "interrupted_metering" not in ops.content.decode()
    assert [
        row["id"]
        for row in client.get("/admin/operations/?issue=interrupted_metering").context["metering"]
    ] == [lease_job.pk]

    # History and lease churn do NOT change tone or onset of the current blocker.
    t1 = t0 + timedelta(minutes=10)
    monkeypatch.setattr(timezone, "now", lambda: t1)
    NotificationDelivery.objects.create(
        schedule=schedule,
        region_revision=system.region.revision,
        scheduled_for=regular_due - timedelta(days=3),
        preparation_deadline=regular_due - timedelta(days=3) + PREPARATION_GRACE,
        available_at=regular_due - timedelta(days=3),
        status=NotificationDeliveryStatus.FAILED,
    )
    EpiasCollectionJob.objects.filter(pk=lease_job.pk).update(
        lease_expires_at=t1 - timedelta(seconds=5)
    )
    _record_at(t1)
    summary_t1 = client.get("/admin/").context["health_summary"]
    assert summary_t1.tone == "attention"
    assert [(c.key, c.since) for c in summary_t1.checks] == [("overdue_notifications", t0)]

    # Valid recovery clears the current warning immediately (history + lease stay harmless).
    t2 = t1 + timedelta(minutes=25)
    monkeypatch.setattr(timezone, "now", lambda: t2)
    NotificationDelivery.objects.filter(pk=blocker.pk).update(
        status=NotificationDeliveryStatus.SENT,
        sent_at=t2 - timedelta(minutes=24),
        transmit_started_at=t2 - timedelta(minutes=24),
        prepared_at=t2 - timedelta(minutes=24),
        forecast_kind="current",
        forecast_complete=True,
    )
    _record_at(t2)
    t3 = t2 + timedelta(minutes=25)
    monkeypatch.setattr(timezone, "now", lambda: t3)
    _record_at(t3)
    for url in ("/admin/", "/admin/operations/"):
        recovered = client.get(url).context["health_summary"]
        assert recovered.tone == "healthy"
        assert recovered.checks == ()

    # A new incident gets its own new onset t4 > t0.
    t4 = t3 + timedelta(minutes=30)
    monkeypatch.setattr(timezone, "now", lambda: t4)
    NotificationDelivery.objects.create(
        schedule=schedule,
        region_revision=system.region.revision,
        scheduled_for=t4 - timedelta(hours=1),
        preparation_deadline=t4 - timedelta(minutes=45),
        available_at=t4 - timedelta(hours=1),
        status=NotificationDeliveryStatus.PENDING,
    )
    _record_at(t4)
    new_summary = client.get("/admin/").context["health_summary"]
    assert [(c.key, c.since) for c in new_summary.checks] == [("overdue_notifications", t4)]
    assert t4 > t0


def test_mixed_weather_counts_exclude_closed_refusals_from_console_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=REFERENCE - timedelta(days=20))
    issue(facts, TOMORROW, REFERENCE, 10.0)
    at = REFERENCE + timedelta(hours=2)
    _dispatched(at)
    monkeypatch.setattr(timezone, "now", lambda: at)
    answering_broker(monkeypatch)

    paid = WeatherService.objects.get(mode="paid")
    paid.incident_sequence = RETURNING_REFUSALS
    paid.save(update_fields=["incident_sequence"])
    for idx in range(RETURNING_REFUSALS):
        resolved_at = at - timedelta(hours=1, minutes=idx)
        WeatherIncident.objects.create(
            service=paid,
            kind=IncidentKind.DENIAL,
            scope="account",
            scope_key=f"closed-{idx}",
            status="resolved",
            generation=idx + 1,
            opened_at=at - timedelta(hours=2, minutes=idx),
            last_observed_at=at - timedelta(hours=2, minutes=idx),
            resolved_at=resolved_at,
            resolution_evidence_kind=REQUEST_ACCEPTED,
            resolution_evidence_at=resolved_at,
            resolution_reference=f"accepted:{idx}",
        )

    # Watchdog records the closed-refusal alarm at `at`; console stays healthy.
    _record_at(at)
    report = delivery_health(at)
    assert report.counts["weather_history_stopped"] == 1
    assert report.alarms["weather_history_stopped"] == 1
    client, _ = verified_admin()
    for url in ("/admin/", "/admin/operations/"):
        summary = client.get(url).context["health_summary"]
        assert summary.tone == "healthy"
        assert summary.checks == ()
    settings_filtered = client.get("/admin/settings/?issue=weather_history_stopped")
    assert settings_filtered.context["health_filter"].count == 0
    assert "refused and accepted again 3 times" in settings_filtered.content.decode()

    # Ten minutes later, add an open stopped point -> console shows count 1 and the point's own
    # stopped_at onset, never inheriting the earlier closed-refusal HealthFault onset.
    later = at + timedelta(minutes=10)
    _dispatched(later)
    monkeypatch.setattr(timezone, "now", lambda: later)
    feed = weather_feed(plant, "stopped", stop_reason="request_refused")
    feed.stopped_at = later
    feed.save(update_fields=["stopped_at"])
    mixed_report = delivery_health(later)
    assert mixed_report.counts["weather_history_stopped"] == 2
    for url in ("/admin/", "/admin/operations/"):
        checks = {c.key: c for c in client.get(url).context["health_summary"].checks}
        assert checks["weather_history_stopped"].count == 1
        assert checks["weather_history_stopped"].since == later
    assert (
        client.get("/admin/settings/?issue=weather_history_stopped").context["health_filter"].count
        == 1
    )

    # Clear the stopped point and open an account refusal at `later` -> console shows count 1 and
    # the open incident's own opened_at onset.
    feed.delete()
    deny_access(later)
    account_report = delivery_health(later)
    assert account_report.counts["weather_history_stopped"] == 2
    for url in ("/admin/", "/admin/operations/"):
        checks_account = {c.key: c for c in client.get(url).context["health_summary"].checks}
        assert checks_account["weather_history_stopped"].count == 1
        assert checks_account["weather_history_stopped"].since == later

    # Resolve the open account refusal and pause admission (no owner timestamp) -> count 1, no
    # fabricated onset inherited from the closed-refusal HealthFault.
    WeatherIncident.objects.filter(service=paid, status="open").update(
        status="resolved",
        resolved_at=later + MINUTE,
        resolution_evidence_kind=REQUEST_ACCEPTED,
        resolution_evidence_at=later + MINUTE,
        resolution_reference="accepted:open",
    )
    paid.admission_paused = True
    paid.save(update_fields=["admission_paused"])
    for url in ("/admin/", "/admin/operations/"):
        checks_paused = {c.key: c for c in client.get(url).context["health_summary"].checks}
        assert checks_paused["weather_history_stopped"].count == 1
        assert checks_paused["weather_history_stopped"].since is None


def test_paused_and_reopened_market_and_official_scopes_return_to_warnings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=REFERENCE - timedelta(days=20))
    issue(facts, TOMORROW, REFERENCE, 10.0)
    at = REFERENCE + timedelta(hours=2)
    _dispatched(at)
    monkeypatch.setattr(timezone, "now", lambda: at)
    answering_broker(monkeypatch)
    client, operator = verified_admin()

    # 1. Official schedule incident: active -> stopped (passive) -> reopened (active warning).
    provider = JobProvider()
    monkeypatch.setattr("pyracast.metering.official_schedules.get_epias_client", lambda: provider)
    mapping = manual_mapping(system, plant)
    job = OfficialScheduleJob.objects.create(mapping=mapping, target_date=PLAN_DAY, available_at=at)
    provider.error = EpiasError("invalid_epias_schema", received=True)
    assert not run_official_schedule_job(job.pk, now=at)
    unit = OfficialResource.objects.get()
    assert OfficialIncident.objects.filter(status="open", resource=unit).exists()

    assert {c.key for c in client.get("/admin/").context["health_summary"].checks} >= {
        "official_schedule_incidents"
    }
    revoke_official_schedule(mapping.pk, actor=operator)
    stop_official_resource(
        unit.pk, actor=operator, expected_revision=unit.revision, reason="Paused"
    )

    for url in ("/admin/", "/admin/operations/"):
        checks = {c.key for c in client.get(url).context["health_summary"].checks}
        assert "official_schedule_incidents" not in checks
        assert "stopped_official_schedule_incidents" not in checks
    stopped_view = client.get("/admin/operations/?issue=stopped_official_schedule_incidents")
    assert stopped_view.status_code == 200
    assert stopped_view.context["official_incidents"].paginator.count == 1

    unit.refresh_from_db()
    reopen_official_resource(
        unit.pk, actor=operator, expected_revision=unit.revision, reason="Back"
    )
    assert "official_schedule_incidents" in {
        c.key for c in client.get("/admin/").context["health_summary"].checks
    }

    # Stop official unit again so we can isolate market feed stop/reopen cleanly.
    unit.refresh_from_db()
    stop_official_resource(
        unit.pk, actor=operator, expected_revision=unit.revision, reason="Paused again"
    )

    # 2. Shared meter collection incident: active -> stopped (passive) -> reopened (active warning).
    connect(plant, system.admin)
    feed = MeterCollection.objects.get(
        source_kind="realtime_generation", metersubscription__plant=plant
    )
    MeterIncident.objects.create(collection=feed, fault_kind="response_changed", opened_at=at)
    assert "open_market_incidents" in {
        c.key for c in client.get("/admin/").context["health_summary"].checks
    }
    MeterSubscription.objects.filter(collection=feed).update(active=False)
    set_collection_active(
        operator.pk, feed.pk, active=False, expected_version=feed.state_version, reason="Paused"
    )
    for url in ("/admin/", "/admin/operations/"):
        checks = {c.key for c in client.get(url).context["health_summary"].checks}
        assert "open_market_incidents" not in checks
        assert "paused_market_incidents" not in checks
    assert (
        "The response format changed." in client.get("/admin/market-collection/").content.decode()
    )

    feed.refresh_from_db()
    set_collection_active(
        operator.pk, feed.pk, active=True, expected_version=feed.state_version, reason="Back"
    )
    assert "open_market_incidents" in {
        c.key for c in client.get("/admin/").context["health_summary"].checks
    }


def test_internal_silent_customer_visibility_and_direct_issue_urls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    internal_sys, internal_plant = neutral_plant(monkeypatch, label="internal")
    Tenant.objects.filter(pk=internal_sys.tenant.pk).update(is_internal=True)
    internal_facts = enroll(
        internal_sys, internal_plant, monkeypatch, at=REFERENCE - timedelta(days=20)
    )
    issue(internal_facts, TOMORROW, REFERENCE, 10.0)
    for back in (3, 4, 5):
        _late_check(internal_plant, REFERENCE - timedelta(days=back))
    pending_slot(internal_plant, REFERENCE)

    at = REFERENCE + timedelta(hours=1)
    _dispatched(at)
    monkeypatch.setattr(timezone, "now", lambda: at)
    answering_broker(monkeypatch)
    client, _ = verified_admin()

    # Internal-only issues never enter the main warning title; internal section keeps warnings.
    overview = client.get("/admin/")
    assert overview.context["health_summary"].tone == "healthy"
    assert overview.context["health_summary"].checks == ()
    ops = client.get("/admin/operations/")
    assert ops.context["health_summary"].tone == "healthy"
    assert [c.key for c in ops.context["internal_checks"]] == ["overdue_method_jobs"]

    # Silent vs customer visibility keeps customer-first ordering.
    silent_sys, silent_plant = make_plant(monkeypatch, label="silent")
    only_pyracast_looks(silent_sys)
    connect(silent_plant, silent_sys.admin)
    live_sys, live_plant = make_plant(monkeypatch, label="live")
    only_pyracast_looks(live_sys)
    connect(live_plant, live_sys.admin)
    later = at + timedelta(days=5)
    _dispatched(later)
    monkeypatch.setattr(timezone, "now", lambda: later)
    silent_only = {c.key: c for c in client.get("/admin/").context["health_summary"].checks}
    assert silent_only["meter_days_missing"].category == "review"

    mail_to(live_plant)
    both = {c.key: c for c in client.get("/admin/").context["health_summary"].checks}
    assert (both["meter_days_missing"].category, both["meter_days_missing"].count) == ("action", 2)
    listed_plants = client.get("/admin/plants/?issue=meter_days_missing").context["plants"]
    assert [p.id for p in listed_plants] == [live_plant.region_id, silent_plant.region_id]

    # Direct issue URLs stay usable for verified admin and refused for ordinary workspace members.
    member_client = Client()
    member_client.force_login(live_sys.member)
    for url in (
        "/admin/plants/?issue=morning_weather_late",
        "/admin/plants/?issue=weather_unreadable",
        "/admin/plants/?issue=weather_model_silent",
        "/admin/operations/?issue=failed_notifications",
        "/admin/operations/?issue=interrupted_metering",
        "/admin/operations/?issue=stopped_official_schedule_incidents",
    ):
        assert client.get(url).status_code == 200, url
        denied = member_client.get(url)
        assert denied.status_code == 302, url
        assert denied["Location"].startswith(reverse("admin:login")), url


def test_watched_source_states_handles_empty_expired_waits_disabled_store_and_unasked_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 28, 9, 15, tzinfo=UTC)
    assert watched_source_states(now, ()) == []

    # ICON has a newer CentreRun than an older held CentreRunState -> CentreRun stays latest.
    older_icon = icon_run(TOMORROW - DAY)
    newer_icon = icon_run(TOMORROW)
    CentreRunState.objects.create(
        source=Source.ICON,
        starts_at=older_icon.starts_at,
        first_seen_at=older_icon.starts_at + HOUR,
        held_at=older_icon.starts_at + HOUR,
    )
    CentreRun.objects.create(
        source=Source.ICON,
        starts_at=newer_icon.starts_at,
        day=newer_icon.day,
        part=0,
        road=Road.DWD.value,
        gap="",
        published_at=newer_icon.starts_at + HOUR,
        first_seen_at=newer_icon.starts_at + HOUR,
        read_at=newer_icon.starts_at + HOUR,
        layout={},
        sha256="0" * 64,
        content=b"x",
    )
    (icon_state,) = watched_source_states(now, [Source.ICON])
    assert icon_state.last_starts_at == newer_icon.starts_at

    # Hosted IFS with expired road wait, unasked error, and disabled public store.
    ifs_00 = ifs_runs(TOMORROW)[1]
    CentreRunState.objects.create(
        source=Source.IFS,
        starts_at=ifs_00.starts_at,
        last_error="not_ready",
        last_asked_at=None,
        road_waits={Road.AWS.value: (now - MINUTE).isoformat()},
    )
    WeatherService.objects.filter(mode=OpenMeteoRoad.STORE.value).update(in_use=False)
    (ifs_state,) = watched_source_states(now, [Source.IFS])
    assert ifs_state.road_waits == ()
    assert ifs_state.store_disabled is True
    assert ifs_state.last_error == "not_ready"

    monkeypatch.setattr(timezone, "now", lambda: now)
    client, _ = verified_admin()
    settings_html = client.get("/admin/settings/").content.decode()
    assert "Public store is off." in settings_html
    assert "run not published yet." in settings_html


def test_watched_source_states_uses_single_snapshot_and_keeps_active_hold_over_queued_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from pyracast.weather_centres.reads import silent_sources, watched_sources
    from pyracast.weather_centres.runs import bid_run, weathernext_runs

    now = datetime(2026, 12, 28, 9, 15, tzinfo=UTC)
    assert silent_sources(now, ()) == []
    wn_older = weathernext_runs(TOMORROW)[0]
    wn_newer = bid_run(TOMORROW)
    assert wn_older.starts_at < wn_newer.starts_at

    # 1. Real writer records an active Google road wait and HTTP 503 refusal on the older run.
    assert claim_try(wn_older, now - timedelta(minutes=5)) is not None
    hold_until = now + timedelta(minutes=20)
    record_outcome(
        wn_older,
        now=now - timedelta(minutes=4),
        next_ask=hold_until,
        broken_answers=1,
        last_error="http_503",
        first_seen_at=None,
        held_at=None,
        road_waits={Road.GOOGLE: hold_until},
        point_refusals={},
    )
    # 2. Dispatcher queues the newer run before it has been tried.
    assert claim_dispatch(wn_newer, now - MINUTE)

    # Single SQL query reads silence, last arrival, bounded unheld evidence, and store status in
    # one MVCC snapshot so a concurrent arrival cannot render as arrived and Silent together.
    with CaptureQueriesContext(connection) as queries:
        states = watched_source_states(now, watched_sources())
    assert len(queries) == 1
    wn_state = next(item for item in states if item.source == Source.WEATHERNEXT)
    assert wn_state.pending_starts_at == wn_older.starts_at
    assert wn_state.last_error == "http_503"
    assert wn_state.road_waits == ((Road.GOOGLE, hold_until),)

    monkeypatch.setattr(timezone, "now", lambda: now)
    client, _ = verified_admin()
    html = client.get("/admin/settings/").content.decode()
    assert "HTTP 503" in html
    assert "google (" in html

    # Even if the newer run is tried and gets not_ready, the active road hold stays visible.
    assert claim_try(wn_newer, now) is not None
    record_outcome(
        wn_newer,
        now=now,
        next_ask=now + timedelta(minutes=5),
        broken_answers=0,
        last_error="not_ready",
        first_seen_at=None,
        held_at=None,
        road_waits={},
        point_refusals={},
    )
    (wn_after,) = watched_source_states(now, [Source.WEATHERNEXT])
    assert wn_after.pending_starts_at == wn_older.starts_at
    assert wn_after.road_waits == ((Road.GOOGLE, hold_until),)

    # Once the newer run arrives and the older road wait expires, the superseded older
    # unheld error is no longer surfaced as current evidence.
    CentreRun.objects.create(
        source=Source.WEATHERNEXT,
        starts_at=wn_newer.starts_at,
        day=wn_newer.day,
        part=0,
        road=Road.GOOGLE.value,
        gap="",
        published_at=now + MINUTE,
        first_seen_at=now + MINUTE,
        read_at=now + MINUTE,
        layout={},
        sha256="0" * 64,
        content=b"x",
    )
    record_outcome(
        wn_newer,
        now=now + MINUTE,
        next_ask=None,
        broken_answers=0,
        last_error="",
        first_seen_at=now + MINUTE,
        held_at=now + MINUTE,
        road_waits={},
        point_refusals={},
    )
    (wn_settled,) = watched_source_states(hold_until + MINUTE, [Source.WEATHERNEXT])
    assert wn_settled.last_starts_at == wn_newer.starts_at
    assert wn_settled.pending_starts_at is None
    assert wn_settled.last_error == ""
    assert wn_settled.road_waits == ()


def test_past_heavy_statement_sample_appears_in_operations_diagnostics_with_sample_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zoneinfo import ZoneInfo

    from django.utils.formats import date_format

    from pyracast.orchestration import statement_share

    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=REFERENCE - timedelta(days=20))
    issue(facts, TOMORROW, REFERENCE, 10.0)
    answering_broker(monkeypatch)

    t0 = REFERENCE
    t1 = t0 + HOUR
    samples = iter([{"1": 0.0, "2": 0.0}, {"1": 700.0, "2": 200.0}])
    monkeypatch.setattr(statement_share, "_read_totals", lambda: next(samples))
    statement_share.measure_statements(t0)
    statement_share.measure_statements(t1)

    t_later = t1 + timedelta(hours=12)
    _dispatched(t_later)
    monkeypatch.setattr(timezone, "now", lambda: t_later)
    assert delivery_health(t_later).heavy_statement is not None

    client, _ = verified_admin()
    overview = client.get("/admin/")
    assert overview.context["health_summary"].tone == "healthy"
    assert overview.context["health_summary"].checks == ()

    ops = client.get("/admin/operations/")
    assert ops.context["health_summary"].tone == "healthy"
    assert ops.context["health_summary"].checks == ()
    diag = {c.key: c for c in ops.context["diagnostic_checks"]}
    assert "heavy_statement" in diag
    assert diag["heavy_statement"].since is None
    expected_stamp = date_format(t1.astimezone(ZoneInfo("Europe/Istanbul")), "j M Y, H:i")
    assert expected_stamp in diag["heavy_statement"].detail
    assert expected_stamp in ops.content.decode()

    # Without a recorded sample time, heavy_statement still stays in diagnostics with empty detail.
    from dataclasses import replace

    from pyracast.platform_admin.health import operations_diagnostics

    no_time_report = replace(delivery_health(t_later), heavy_statement_taken_at=None)
    diag_no_time = {c.key: c for c in operations_diagnostics(no_time_report)}
    assert diag_no_time["heavy_statement"].detail == ""
    assert diag_no_time["heavy_statement"].since is None
