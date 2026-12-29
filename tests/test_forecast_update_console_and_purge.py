import re
from datetime import date, timedelta

import pytest
from django.apps import apps
from django.conf import LazySettings
from django.urls import reverse

from pyracast.orchestration.delivery_health import CHECKS, delivery_health
from pyracast.plants.models import Plant
from pyracast.platform_admin.operations_page import operations_context
from pyracast.regions.models import Region
from pyracast.trash import RETENTION, purge_expired
from tests.support.api import verified_admin
from tests.support.forecast_replay import FIRST, replay_plant
from tests.support.method_issues import LIVE_SLOT

HISTORY_DAYS = (date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27))

pytestmark = pytest.mark.django_db(transaction=True)


def test_console_operations_summary_overdue_alarm_and_trash_purge_order(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    check_keys = {c.key for c in CHECKS}
    assert "overdue_forecast_updates" in check_keys, "overdue_forecast_updates health check missing"

    version_model = apps.get_model("plants", "MethodIssueVersion")
    refusal_model = apps.get_model("plants", "MethodIssueRefusal")
    state_model = apps.get_model("plants", "ForecastUpdateState")

    rp = replay_plant(monkeypatch, settings)
    rp.register()
    for day in HISTORY_DAYS:
        rp.meters(day, kind="realtime_generation", value="20")
    rp.morning(LIVE_SLOT)
    issue = rp.issue_on(FIRST)
    now = LIVE_SLOT + timedelta(hours=2)
    rp.at(now)

    # Create overdue forward-lane state (> 30 min) and verify delivery_health + operations_context.
    state_model.objects.create(
        plant=rp.plant,
        reference_at=LIVE_SLOT,
        slot_at=LIVE_SLOT,
        call_scope="ahead",
        lane="forward",
        priority_band=0,
        focus_date=FIRST,
        automatic_candidate=True,
        target_call_fingerprint="a" * 64,
        due_since=now - timedelta(minutes=35),
        status="pending",
        available_at=now - timedelta(minutes=35),
    )
    report = delivery_health(now)
    assert report.counts["overdue_forecast_updates"] == 1
    assert report.healthy is False

    ctx = operations_context()
    assert "forecast_updates" in ctx
    assert ctx["forecast_updates"]["due_count"] == 1
    assert ctx["forecast_updates"]["oldest_due"]["at"] == now - timedelta(minutes=35)

    # Create version and refusal rows, trash region past retention, and verify purge succeeds.
    version_model.objects.create(
        issue=issue,
        plant=rp.plant,
        capacity=issue.capacity,
        version_number=1,
        call_fingerprint="a" * 64,
        day_fingerprint="b" * 64,
        incident_revision_ids=[],
        reason="outage_record",
        calculated_at=now - timedelta(minutes=2),
        committed_at=now - timedelta(minutes=1),
        inputs=issue.inputs,
        diagnostics=issue.diagnostics,
        payloads=issue.payloads,
        steps=issue.steps,
        stages=issue.stages,
    )
    refusal_model.objects.create(
        issue=issue,
        plant=rp.plant,
        call_fingerprint="c" * 64,
        day_fingerprint="d" * 64,
        reason="weather_withdrawn",
        recorded_at=now,
    )
    Region.objects.filter(pk=rp.system.region.pk).update(
        deleted_at=now - RETENTION - timedelta(days=1),
    )
    purge_expired(now)
    assert not Plant.objects.filter(pk=rp.plant.pk).exists()
    assert not version_model.objects.filter(plant_id=rp.plant.pk).exists()
    assert not refusal_model.objects.filter(plant_id=rp.plant.pk).exists()
    assert not state_model.objects.filter(plant_id=rp.plant.pk).exists()


def test_operations_console_forecast_updates_panel_has_no_noninteractive_tabindex(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    state_model = apps.get_model("plants", "ForecastUpdateState")
    rp = replay_plant(monkeypatch, settings, label="console_panel")
    rp.register()
    now = LIVE_SLOT + timedelta(hours=2)
    rp.at(now)

    state_model.objects.create(
        plant=rp.plant,
        reference_at=LIVE_SLOT,
        slot_at=LIVE_SLOT,
        call_scope="ahead",
        lane="forward",
        priority_band=0,
        focus_date=FIRST,
        automatic_candidate=True,
        target_call_fingerprint="a" * 64,
        due_since=now - timedelta(minutes=35),
        status="pending",
        available_at=now - timedelta(minutes=35),
    )
    state_model.objects.create(
        plant=rp.plant,
        reference_at=LIVE_SLOT,
        slot_at=LIVE_SLOT,
        call_scope="today",
        lane="forward",
        priority_band=0,
        focus_date=FIRST - timedelta(days=1),
        automatic_candidate=True,
        target_call_fingerprint="b" * 64,
        due_since=now - timedelta(minutes=25),
        status="failed",
        settled_at=now - timedelta(minutes=5),
        available_at=now - timedelta(minutes=25),
        last_error="worker_timeout",
    )
    state_model.objects.create(
        plant=rp.plant,
        reference_at=LIVE_SLOT - timedelta(days=1),
        slot_at=LIVE_SLOT - timedelta(days=1),
        call_scope="ahead",
        lane="background",
        priority_band=2,
        focus_date=FIRST - timedelta(days=2),
        automatic_candidate=True,
        target_call_fingerprint="c" * 64,
        due_since=now - timedelta(minutes=40),
        status="refused",
        settled_at=now - timedelta(minutes=10),
        available_at=now - timedelta(minutes=40),
        last_error="weather_withdrawn",
    )
    state_model.objects.create(
        plant=rp.plant,
        reference_at=LIVE_SLOT - timedelta(days=2),
        slot_at=LIVE_SLOT - timedelta(days=2),
        call_scope="today",
        lane="background",
        priority_band=2,
        focus_date=FIRST - timedelta(days=3),
        automatic_candidate=True,
        target_call_fingerprint="d" * 64,
        due_since=now - timedelta(minutes=50),
        status="failed",
        settled_at=now - timedelta(minutes=15),
        available_at=now - timedelta(minutes=50),
        last_error="",
    )

    admin_client, _ = verified_admin()
    response = admin_client.get(reverse("admin:workspace_operations"))
    assert response.status_code == 200
    html = response.content.decode()
    assert 'id="forecast-updates-title"' in html
    assert reverse("admin:workspace_plant", args=(rp.system.region.pk,)) in html
    panel_match = re.search(
        r'<section class="panel" aria-labelledby="forecast-updates-title">.*?</section>',
        html,
        re.DOTALL,
    )
    assert panel_match is not None
    panel_html = panel_match.group(0)
    assert "tabindex=" not in panel_html
    for wrap in re.findall(r'<div class="table-wrap"[^>]*>', html):
        assert "tabindex=" not in wrap, wrap
    reason_cells = re.findall(r'<td data-label="Reason">(.*?)</td>', panel_html, re.DOTALL)
    assert reason_cells == [
        '<span class="code">worker_timeout</span>',
        '<span class="code">weather_withdrawn</span>',
        '<span class="muted">—</span>',
    ]
