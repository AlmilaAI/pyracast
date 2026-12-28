"""Behavioural tests for LATE1: console warnings end when their cause ends."""

import json
import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from io import StringIO
from zoneinfo import ZoneInfo

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Tenant, UserLanguagePreference
from pyracast.epias import EpiasError
from pyracast.hosted_weather.incidents import REQUEST_ACCEPTED, RETURNING_REFUSALS
from pyracast.hosted_weather.models import IncidentKind, WeatherIncident, WeatherService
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
from pyracast.openmeteo.access import Road as OpenMeteoRoad
from pyracast.orchestration import statement_share
from pyracast.orchestration.delivery_health import DISPATCH_LAG, Window, delivery_health
from pyracast.orchestration.fault_observation import observation
from pyracast.orchestration.models import DispatcherPhase, DispatcherStatus
from pyracast.orchestration.standing_faults import acknowledge, record
from pyracast.plants import production_import_jobs as import_jobs
from pyracast.plants.models import Plant, ProductionImportJob
from pyracast.platform_admin.health import operations_diagnostics
from pyracast.weather_centres.models import CentreRun, CentreRunState
from pyracast.weather_centres.reads import silent_sources, watched_source_states, watched_sources
from pyracast.weather_centres.runs import (
    DAY,
    HOSTED_MODELS,
    Road,
    Run,
    Source,
    aifs_runs,
    bid_run,
    icon_run,
    ifs_runs,
    later_runs,
    weathernext_runs,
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
from tests.support.domain import System
from tests.support.metering import connect
from tests.support.method_email import issue
from tests.support.method_issues import enroll, neutral_plant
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


def _healthy_plant(
    monkeypatch: pytest.MonkeyPatch, *, label: str = "plant"
) -> tuple[System, Plant]:
    system, plant = neutral_plant(monkeypatch, label=label)
    facts = enroll(system, plant, monkeypatch, at=REFERENCE - timedelta(days=20))
    issue(facts, TOMORROW, REFERENCE, 10.0)
    answering_broker(monkeypatch)
    return system, plant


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


@pytest.mark.parametrize(("language", "dated"), [("en", "25 Dec 2026"), ("tr", "25 Ara 2026")])
def test_late_morning_history_stays_out_of_live_warnings_while_dated_record_remains_accessible(
    monkeypatch: pytest.MonkeyPatch, language: str, dated: str
) -> None:
    system, plant = _healthy_plant(monkeypatch)
    for back in (3, 4, 5):
        _late_check(plant, REFERENCE - timedelta(days=back))
    at = REFERENCE + timedelta(minutes=25)
    _dispatched(at)
    monkeypatch.setattr(timezone, "now", lambda: at)
    client, admin = verified_admin()
    UserLanguagePreference.objects.create(user=admin, language=language)

    report = delivery_health(at)
    assert report.counts["morning_weather_late"] == 1
    assert "morning_weather_late" not in report.alarms
    for url in ("/admin/", "/admin/operations/"):
        summary = client.get(url).context["health_summary"]
        assert (summary.tone, summary.checks) == ("healthy", ())

    ops = client.get("/admin/operations/")
    assert [c.key for c in ops.context["history_checks"]] == ["morning_weather_late"]
    plants = client.get("/admin/plants/?issue=morning_weather_late")
    assert [row.id for row in plants.context["plants"]] == [system.region.pk]
    assert dated in plants.content.decode()


def test_hosted_source_silence_clears_only_on_qualifying_arrival(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for factory in (ifs_runs, aifs_runs):
        _keep_hosted_state(factory(TOMORROW)[0], timedelta(hours=6))
        _keep_hosted_state(factory(TOMORROW - DAY)[1], timedelta(hours=9))
    pre_bid = datetime.combine(TOMORROW - DAY, time(9, 10), UTC)
    answering_broker(monkeypatch)
    _record_at(pre_bid)
    monkeypatch.setattr(timezone, "now", lambda: pre_bid)
    client, _ = verified_admin()

    # Silent weather warning names affected hosted sources, omits onset, and links to Settings.
    for url in ("/admin/", "/admin/operations/"):
        checks = {c.key: c for c in client.get(url).context["health_summary"].checks}
        assert checks["weather_centre_silent"].count == 2
        assert checks["weather_centre_silent"].since is None
        assert "ECMWF IFS" in checks["weather_centre_silent"].detail
        assert "ECMWF AIFS" in checks["weather_centre_silent"].detail

    page_path, anchor = (
        client.get("/admin/").context["health_summary"].checks[0].action_url.split("#")
    )
    settings_html = client.get(page_path).content.decode()
    assert f'id="{anchor}"' in settings_html
    assert "ECMWF IFS" in settings_html
    assert "ECMWF AIFS" in settings_html
    assert "days held:" not in settings_html

    # Retry failure + store wait does not clear; Settings surfaces hold and HTTP 503 evidence.
    ifs_00, aifs_00 = ifs_runs(TOMORROW)[1], aifs_runs(TOMORROW)[1]
    assert claim_try(ifs_00, pre_bid + MINUTE) is not None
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
    retry_html = client.get(page_path).content.decode()
    assert "HTTP 503" in retry_html
    assert "Road hold:" in retry_html
    assert "Public store paused until" in retry_html

    record_hosted_arrival(HOSTED_MODELS[Source.AIFS], aifs_00.starts_at, t_retry + MINUTE)
    t_other = t_retry + 2 * MINUTE
    _dispatched(t_other)
    monkeypatch.setattr(timezone, "now", lambda: t_other)
    checks_other = {c.key: c for c in client.get("/admin/").context["health_summary"].checks}
    assert checks_other["weather_centre_silent"].detail == "ECMWF IFS"

    record_hosted_arrival(HOSTED_MODELS[Source.IFS], ifs_00.starts_at, t_other + MINUTE)
    WeatherService.objects.filter(mode=OpenMeteoRoad.STORE.value).update(rate_limited_until=None)
    _record_at(t_other + 2 * MINUTE)

    def assert_clear(at: datetime) -> None:
        _dispatched(at)
        monkeypatch.setattr(timezone, "now", lambda: at)
        output = StringIO()
        call_command("check_delivery_health", "--record", stdout=output)
        report = json.loads(output.getvalue())
        assert report["healthy"] is True
        assert report["weather_centre_silent"] == 0
        assert report["alarms"] == {}
        assert report["notices"] == []
        for url in ("/admin/", "/admin/operations/"):
            assert client.get(url).context["health_summary"].checks == ()
        settings = client.get(page_path)
        states = {
            row["state"].source: row["state"] for row in settings.context["collected_sources"]
        }
        assert states[Source.IFS].last_starts_at == ifs_00.starts_at
        assert states[Source.IFS].last_arrived_at == t_other + MINUTE
        assert not any(state.silent for state in states.values())
        assert "Silent" not in settings.content.decode()

    t_claim = t_other + HOUR
    assert claim_try(ifs_00, t_claim) is not None
    assert_clear(t_claim)
    t_refused = t_claim + MINUTE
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
    assert_clear(t_refused)


def test_weathernext_06z_arrival_clears_console_in_istanbul_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _store_wn(starts_at: datetime, day: date, published_at: datetime) -> None:
        CentreRun.objects.create(
            source=Source.WEATHERNEXT,
            starts_at=starts_at,
            day=day,
            part=0,
            road="google",
            gap="",
            published_at=published_at,
            first_seen_at=published_at + MINUTE,
            read_at=published_at + 2 * MINUTE,
            layout={"points": [[39.0, 32.0]]},
            sha256="0" * 64,
            content=b"x",
        )

    prev_18 = weathernext_runs(TOMORROW)[0]
    _store_wn(prev_18.starts_at, prev_18.day, prev_18.starts_at + timedelta(hours=5))
    target_06 = later_runs(TOMORROW)[1]
    at = target_06.starts_at + timedelta(hours=10)
    answering_broker(monkeypatch)
    _dispatched(at)
    monkeypatch.setattr(timezone, "now", lambda: at)
    client, _ = verified_admin()

    # An earlier-day WeatherNext renewal (FOR_TODAY, not 06 UTC) must not clear silence.
    renewal_00 = bid_run(TOMORROW)
    _store_wn(renewal_00.starts_at, TOMORROW - DAY, renewal_00.starts_at + timedelta(hours=5))
    assert silent_sources(at, (Source.WEATHERNEXT,)) == [Source.WEATHERNEXT]
    for url in ("/admin/", "/admin/operations/"):
        checks = {c.key: c for c in client.get(url).context["health_summary"].checks}
        assert "Google WeatherNext 3 mean" in checks["weather_centre_silent"].detail
    wn_before = next(
        row["state"]
        for row in client.get("/admin/settings/").context["collected_sources"]
        if row["state"].source == Source.WEATHERNEXT
    )
    assert (wn_before.silent, wn_before.last_starts_at) == (True, prev_18.starts_at)

    # A qualifying 06:00 UTC arrival clears both UTC watchdog and Istanbul-localized console pages.
    pub_06 = target_06.starts_at + timedelta(hours=5)
    _store_wn(target_06.starts_at, target_06.day - DAY, pub_06)
    assert silent_sources(at, (Source.WEATHERNEXT,)) == []
    assert delivery_health(at).counts["weather_centre_silent"] == 0
    for url in ("/admin/", "/admin/operations/"):
        assert client.get(url).context["health_summary"].checks == ()
    wn_after = next(
        row["state"]
        for row in client.get("/admin/settings/").context["collected_sources"]
        if row["state"].source == Source.WEATHERNEXT
    )
    assert (wn_after.silent, wn_after.last_starts_at, wn_after.last_arrived_at) == (
        False,
        target_06.starts_at,
        pub_06,
    )


def test_history_and_claimable_lease_churn_leave_blocker_tone_and_onset_alone_until_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = _healthy_plant(monkeypatch)
    t0 = REFERENCE + timedelta(hours=2)
    monkeypatch.setattr(timezone, "now", lambda: t0)
    linked = connect(plant, system.admin)
    EpiasCollectionJob.objects.all().delete()
    schedule = ReminderSchedule.objects.create(
        region=system.region, enabled=True, effective_from=t0 - timedelta(days=2)
    )
    regular_due = datetime(2026, 12, 28, 6, 0, tzinfo=UTC)
    blocker = NotificationDelivery.objects.create(
        schedule=schedule,
        region_revision=system.region.revision,
        scheduled_for=regular_due,
        preparation_deadline=regular_due + PREPARATION_GRACE,
        available_at=regular_due,
        status=NotificationDeliveryStatus.PENDING,
    )
    NotificationDelivery.objects.create(
        schedule=schedule,
        region_revision=system.region.revision,
        scheduled_for=regular_due - timedelta(days=1),
        preparation_deadline=regular_due - timedelta(days=1) + PREPARATION_GRACE,
        available_at=regular_due - timedelta(days=1),
        status=NotificationDeliveryStatus.FAILED,
    )
    imp, _ = import_jobs.upload(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        SimpleUploadedFile("bad.csv", b"Start,End,MW\n2026-12-01 12:00,2026-12-01 13:00,10\n"),
    )
    ProductionImportJob.objects.filter(pk=imp.pk).update(
        status="stopped",
        stop_reason="attempts_exhausted",
        finished_at=t0 - timedelta(minutes=10),
        file_bytes=None,
    )
    assert plant.current_configuration is not None
    lease_job = EpiasCollectionJob.objects.create(
        connection=linked,
        plant=plant,
        configuration=plant.current_configuration,
        connection_revision=linked.revision,
        provider_plant={"id": linked.provider_plant_id, "eic": linked.eic},
        target_date=t0.date() - timedelta(days=1),
        scheduled_for=t0 - HOUR,
        available_at=t0 - HOUR,
        status=EpiasJobStatus.RUNNING,
        lease_token=uuid.uuid4(),
        lease_expires_at=t0 - MINUTE,
    )
    _record_at(t0)
    client, _ = verified_admin()

    for url in ("/admin/", "/admin/operations/"):
        summary = client.get(url).context["health_summary"]
        assert summary.tone == "attention"
        assert [(c.key, c.since) for c in summary.checks] == [("overdue_notifications", t0)]
    ops = client.get("/admin/operations/")
    assert {c.key for c in ops.context["history_checks"]} == {
        "failed_notifications",
        "failed_production_imports",
    }
    assert "interrupted_metering" not in ops.content.decode()
    assert [
        row["id"]
        for row in client.get("/admin/operations/?issue=interrupted_metering").context["metering"]
    ] == [lease_job.pk]

    # History and lease churn leave tone and onset unchanged; valid recovery clears and a new
    # blocker gets its own onset.
    t1 = t0 + timedelta(minutes=10)
    monkeypatch.setattr(timezone, "now", lambda: t1)
    EpiasCollectionJob.objects.filter(pk=lease_job.pk).update(lease_expires_at=t1 - MINUTE)
    _record_at(t1)
    assert [(c.key, c.since) for c in client.get("/admin/").context["health_summary"].checks] == [
        ("overdue_notifications", t0)
    ]

    t2 = t1 + timedelta(minutes=10)
    monkeypatch.setattr(timezone, "now", lambda: t2)
    NotificationDelivery.objects.filter(pk=blocker.pk).update(
        status=NotificationDeliveryStatus.SENT,
        sent_at=t2,
        transmit_started_at=t2,
        prepared_at=t2,
        forecast_kind="current",
        forecast_complete=True,
    )
    _record_at(t2)
    assert client.get("/admin/").context["health_summary"].tone == "healthy"

    t3 = t2 + timedelta(minutes=10)
    monkeypatch.setattr(timezone, "now", lambda: t3)
    NotificationDelivery.objects.create(
        schedule=schedule,
        region_revision=system.region.revision,
        scheduled_for=regular_due + timedelta(minutes=5),
        preparation_deadline=regular_due + timedelta(minutes=5) + PREPARATION_GRACE,
        available_at=regular_due + timedelta(minutes=5),
        status=NotificationDeliveryStatus.PENDING,
    )
    _record_at(t3)
    assert [(c.key, c.since) for c in client.get("/admin/").context["health_summary"].checks] == [
        ("overdue_notifications", t3)
    ]


def test_mixed_weather_counts_exclude_closed_refusals_and_use_open_obstacle_onset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant = _healthy_plant(monkeypatch)
    at = REFERENCE + timedelta(hours=2)
    monkeypatch.setattr(timezone, "now", lambda: at)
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
    _record_at(at)
    assert delivery_health(at).alarms["weather_history_stopped"] == 1
    client, _ = verified_admin()
    for url in ("/admin/", "/admin/operations/"):
        assert client.get(url).context["health_summary"].checks == ()
    assert (
        client.get("/admin/settings/?issue=weather_history_stopped").context["health_filter"].count
        == 0
    )

    later = at + timedelta(minutes=10)
    _dispatched(later)
    monkeypatch.setattr(timezone, "now", lambda: later)
    feed = weather_feed(plant, "stopped", stop_reason="request_refused")
    feed.stopped_at = later
    feed.save(update_fields=["stopped_at"])
    assert delivery_health(later).counts["weather_history_stopped"] == 2
    for url in ("/admin/", "/admin/operations/"):
        checks = {c.key: c for c in client.get(url).context["health_summary"].checks}
        assert (
            checks["weather_history_stopped"].count,
            checks["weather_history_stopped"].since,
        ) == (
            1,
            later,
        )

    feed.delete()
    deny_access(later)
    checks_account = {c.key: c for c in client.get("/admin/").context["health_summary"].checks}
    assert (
        checks_account["weather_history_stopped"].count,
        checks_account["weather_history_stopped"].since,
    ) == (1, later)

    WeatherIncident.objects.filter(service=paid, status="open").update(
        status="resolved",
        resolved_at=later + MINUTE,
        resolution_evidence_kind=REQUEST_ACCEPTED,
        resolution_evidence_at=later + MINUTE,
        resolution_reference="accepted:open",
    )
    paid.admission_paused = True
    paid.save(update_fields=["admission_paused"])
    checks_paused = {c.key: c for c in client.get("/admin/").context["health_summary"].checks}
    assert (
        checks_paused["weather_history_stopped"].count,
        checks_paused["weather_history_stopped"].since,
    ) == (1, None)


def test_paused_reopened_scopes_visibility_and_direct_issue_urls(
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

    # Official schedule incident: active -> stopped (passive) -> reopened (active warning).
    provider = JobProvider()
    monkeypatch.setattr("pyracast.metering.official_schedules.get_epias_client", lambda: provider)
    mapping = manual_mapping(system, plant)
    job = OfficialScheduleJob.objects.create(mapping=mapping, target_date=PLAN_DAY, available_at=at)
    provider.error = EpiasError("invalid_epias_schema", received=True)
    assert not run_official_schedule_job(job.pk, now=at)
    unit = OfficialResource.objects.get()
    assert OfficialIncident.objects.filter(status="open", resource=unit).exists()
    assert "official_schedule_incidents" in {
        c.key for c in client.get("/admin/").context["health_summary"].checks
    }
    revoke_official_schedule(mapping.pk, actor=operator)
    stop_official_resource(
        unit.pk, actor=operator, expected_revision=unit.revision, reason="Paused"
    )
    assert not (
        {"official_schedule_incidents", "stopped_official_schedule_incidents"}
        & {c.key for c in client.get("/admin/").context["health_summary"].checks}
    )
    unit.refresh_from_db()
    reopen_official_resource(
        unit.pk, actor=operator, expected_revision=unit.revision, reason="Back"
    )
    assert "official_schedule_incidents" in {
        c.key for c in client.get("/admin/").context["health_summary"].checks
    }
    unit.refresh_from_db()
    stop_official_resource(unit.pk, actor=operator, expected_revision=unit.revision, reason="Done")

    # Shared meter incident: active -> paused (passive) -> reopened (active warning).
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
    assert not (
        {"open_market_incidents", "paused_market_incidents"}
        & {c.key for c in client.get("/admin/").context["health_summary"].checks}
    )
    feed.refresh_from_db()
    set_collection_active(
        operator.pk, feed.pk, active=True, expected_version=feed.state_version, reason="Back"
    )
    assert "open_market_incidents" in {
        c.key for c in client.get("/admin/").context["health_summary"].checks
    }

    # Internal-only warning stays out of main title; customer-first ordering & access hold.
    internal_sys, _internal_plant = neutral_plant(monkeypatch, label="internal")
    Tenant.objects.filter(pk=internal_sys.tenant.pk).update(is_internal=True)
    assert "plants_not_forecast_yet" not in {
        c.key for c in client.get("/admin/").context["health_summary"].checks
    }
    assert "plants_not_forecast_yet" in {
        c.key for c in client.get("/admin/operations/").context["internal_checks"]
    }
    silent_sys, silent_plant = make_plant(monkeypatch, label="silent")
    live_sys, live_plant = make_plant(monkeypatch, label="live")
    for sys_item, p_item in ((silent_sys, silent_plant), (live_sys, live_plant)):
        only_pyracast_looks(sys_item)
        connect(p_item, sys_item.admin)
    mail_to(live_plant)
    later = at + timedelta(days=5)
    _dispatched(later)
    monkeypatch.setattr(timezone, "now", lambda: later)
    listed_ids = [
        p.id for p in client.get("/admin/plants/?issue=meter_days_missing").context["plants"]
    ]
    assert listed_ids[0] == live_plant.region_id
    assert listed_ids.index(live_plant.region_id) < listed_ids.index(silent_plant.region_id)

    member_client = Client()
    member_client.force_login(live_sys.member)
    for url in (
        "/admin/plants/?issue=morning_weather_late",
        "/admin/operations/?issue=failed_notifications",
        "/admin/operations/?issue=stopped_official_schedule_incidents",
    ):
        assert client.get(url).status_code == 200
        denied = member_client.get(url)
        assert denied.status_code == 302
        assert denied["Location"].startswith(reverse("admin:login"))


def test_settings_source_evidence_and_heavy_statement_diagnostic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 28, 9, 15, tzinfo=UTC)
    assert watched_source_states(now, ()) == []
    assert silent_sources(now, ()) == []

    # Single-snapshot read keeps active Google hold / HTTP 503 visible over a newer queued run.
    wn_older, wn_newer = weathernext_runs(TOMORROW)[0], bid_run(TOMORROW)
    hold_until = now + timedelta(minutes=20)
    assert claim_try(wn_older, now - timedelta(minutes=5)) is not None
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
    assert claim_dispatch(wn_newer, now - MINUTE)
    with CaptureQueriesContext(connection) as queries:
        states = watched_source_states(now, watched_sources())
    assert len(queries) == 1
    wn_state = next(item for item in states if item.source == Source.WEATHERNEXT)
    assert (wn_state.pending_starts_at, wn_state.last_error, wn_state.road_waits) == (
        wn_older.starts_at,
        "http_503",
        ((Road.GOOGLE, hold_until),),
    )

    # Newer CentreRun beats older ICON state; disabled store and unasked error render cleanly.
    older_icon, newer_icon = icon_run(TOMORROW - DAY), icon_run(TOMORROW)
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
    assert watched_source_states(now, [Source.ICON])[0].last_starts_at == newer_icon.starts_at
    CentreRunState.objects.create(
        source=Source.IFS,
        starts_at=ifs_runs(TOMORROW)[1].starts_at,
        last_error="not_ready",
        last_asked_at=None,
        road_waits={Road.AWS.value: (now - MINUTE).isoformat()},
    )
    WeatherService.objects.filter(mode=OpenMeteoRoad.STORE.value).update(in_use=False)
    monkeypatch.setattr(timezone, "now", lambda: now)
    client, _ = verified_admin()
    settings_html = client.get("/admin/settings/").content.decode()
    assert "Public store is off." in settings_html
    assert "run not published yet." in settings_html
    assert "HTTP 503" in settings_html

    # Past heavy statement sample appears only in Operations diagnostics with sample time.
    _healthy_plant(monkeypatch)
    t0, t1 = REFERENCE, REFERENCE + HOUR
    samples = iter([{"1": 0.0, "2": 0.0}, {"1": 700.0, "2": 200.0}])
    monkeypatch.setattr(statement_share, "_read_totals", lambda: next(samples))
    statement_share.measure_statements(t0)
    statement_share.measure_statements(t1)
    t_later = t1 + timedelta(hours=12)
    _dispatched(t_later)
    monkeypatch.setattr(timezone, "now", lambda: t_later)
    assert client.get("/admin/").context["health_summary"].tone == "healthy"
    ops = client.get("/admin/operations/")
    assert ops.context["health_summary"].tone == "healthy"
    diag = {c.key: c for c in ops.context["diagnostic_checks"]}
    expected_stamp = date_format(t1.astimezone(ZoneInfo("Europe/Istanbul")), "j M Y, H:i")
    assert diag["heavy_statement"].since is None
    assert expected_stamp in diag["heavy_statement"].detail
    no_time = replace(delivery_health(t_later), heavy_statement_taken_at=None)
    assert {c.key: c for c in operations_diagnostics(no_time)}["heavy_statement"].detail == ""
