import math
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.core import mail
from django.test import Client
from django.utils import timezone
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.forecast_method.contract import (
    DayDiagnostics,
    DayForecast,
    DayStatus,
    HourForecast,
    Member,
)
from pyracast.forecasts.models import CollectionJob
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.morning_opportunities import deliver_morning_opportunity
from pyracast.method_forecasts.retrospective import start_retrospective
from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import METHOD_ISSUE, MORNING_WEATHER, register_actors
from pyracast.plants.capacity import CapacityArray, Row, record_capacity
from pyracast.plants.issued_forecasts import issued_days
from pyracast.plants.models import (
    ArrayPlacement,
    CapacityOrigin,
    MethodIssue,
    MethodIssueOrigin,
    MountKind,
    ThermalClass,
)
from tests.support.customer_ranks import mail_to
from tests.support.method_email import stable_workbook as stable_workbook
from tests.support.method_issues import (
    HISTORY_FROM,
    accept_any_record,
    capacity_of,
    enroll,
    fake_version,
    neutral_plant,
    recorded_access,
    sample_stages,
    weather_transport,
)
from tests.support.morning import (
    DAY,
    HOUR,
    MINUTE,
    REFERENCE,
    TICK,
    TODAY,
    TOMORROW,
    Morning,
    hold_run,
    weather,
)
from tests.support.morning import morning as morning
from tests.support.retrospective import (
    DAY as RETRO_DAY,
)
from tests.support.retrospective import (
    NOW as RETRO_NOW,
)
from tests.support.retrospective import (
    SLOT as RETRO_SLOT,
)
from tests.support.retrospective import (
    TIMES as RETRO_TIMES,
)
from tests.support.retrospective import (
    held_run,
    retrospective_plant,
)

pytestmark = pytest.mark.django_db(transaction=True)

EAST_FIXED = (
    CapacityArray(
        dc_share=Decimal("1.000000"),
        placement=ArrayPlacement.ROOF,
        mount=MountKind.FIXED,
        tilt=25.0,
        azimuth=90.0,
        gamma_pdc=-0.0038,
        thermal_class=ThermalClass.SEMI_INTEGRATED,
    ),
)
WEST_FIXED = (
    CapacityArray(
        dc_share=Decimal("1.000000"),
        placement=ArrayPlacement.ROOF,
        mount=MountKind.FIXED,
        tilt=25.0,
        azimuth=270.0,
        gamma_pdc=-0.0038,
        thermal_class=ThermalClass.SEMI_INTEGRATED,
    ),
)


def _subcap_day(
    day: date,
    status: DayStatus,
    members: tuple[Member, ...],
    hours: tuple[HourForecast, ...],
    diagnostics: DayDiagnostics,
) -> DayForecast:
    # Sub-cap daylight hours preserve asymmetric clear-sky quarter ratios.
    shaped = tuple(
        HourForecast(hour.start, 24.0 if 8 <= index < 16 else 0.0, hour.source)
        for index, hour in enumerate(hours)
    )
    return DayForecast(day, status, members, shaped, diagnostics, stages=sample_stages(len(hours)))


def _assert_coherent_quarter_payload(
    hourly: dict[str, Any],
    quarter: dict[str, Any],
    *,
    cap_mw: float,
    expect_method_provenance: bool = True,
) -> None:
    assert quarter["resolution_minutes"] == 15
    assert quarter["complete"] is True
    assert "uniform_mean_proration" not in quarter["quality_flags"]
    assert quarter["energy_mwh"] == hourly["energy_mwh"]
    assert quarter["partial_energy_mwh"] == hourly["partial_energy_mwh"]
    if hourly["daylight"]["complete"] is True:
        assert quarter["daylight"]["complete"] is True
        assert quarter["daylight"]["energy_mwh"] == hourly["daylight"]["energy_mwh"]
        assert quarter["daylight"]["partial_energy_mwh"] == hourly["daylight"]["partial_energy_mwh"]
    if expect_method_provenance:
        assert set(quarter["provenance"]) == {"series", "slot_at", "issued_at", "members"}

    hourly_rows = hourly["intervals"]
    quarter_rows = quarter["intervals"]
    assert len(quarter_rows) == 4 * len(hourly_rows)
    cap_q = cap_mw / 4.0
    for hour_index, h_row in enumerate(hourly_rows):
        h_energy = float(h_row["energy_mwh"])
        group = quarter_rows[4 * hour_index : 4 * (hour_index + 1)]
        energies = [float(q["energy_mwh"]) for q in group]
        assert math.fsum(energies) == h_energy
        for q_row, q_energy in zip(group, energies, strict=True):
            assert q_row["complete"] is True
            assert 0.0 <= q_energy <= cap_q
            assert q_row["mean_power_mw"] == 4.0 * q_energy


def test_method_issuance_writes_coherent_quarters_across_dated_layout_change_and_partial_outage(
    morning: Morning,
) -> None:
    configuration = morning.plant.current_configuration
    assert configuration is not None

    # Dated layout transition on TOMORROW: east-facing through TODAY, west-facing from TOMORROW.
    record_capacity(
        morning.plant,
        (
            Row(1, HISTORY_FROM, 70.0, 92.0, arrays=EAST_FIXED),
            Row(2, TOMORROW, 76.0, 100.0, arrays=WEST_FIXED),
        ),
        actor=morning.system.admin,
        origin=CapacityOrigin.PLATFORM,
        recorded_at=REFERENCE - 3 * DAY,
        revision=capacity_of(morning.plant).revision + 1,
    )

    # Ongoing partial outage reduces DC in service without derating the power cap.
    morning.now = REFERENCE - HOUR
    outage_start, _ = local_day_bounds(TODAY, configuration.timezone)
    save_incident(
        WorkspaceMember(morning.system.member),
        morning.system.tenant.pk,
        morning.system.region.pk,
        morning.plant.pk,
        kind="panels",
        title="Half capacity offline",
        notes="",
        starts_at=outage_start,
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=50.0,
    )

    morning.hold_previous()
    fake_version(morning.monkeypatch, make_day=_subcap_day)
    morning.cycle(REFERENCE + TICK, deliver=False)
    job = morning.job()
    deliver_method_issue(job.pk)

    reloaded = list(MethodIssue.objects.filter(plant=morning.plant).order_by("target_date"))
    assert len(reloaded) == 3
    by_day = {row.target_date: row for row in reloaded}

    for day, cap in ((TODAY, 70.0), (TOMORROW, 76.0)):
        row = by_day[day]
        assert row.payloads is not None
        assert row.outage_scenarios is not None
        assert set(row.payloads) == {"15", "60"}
        assert set(row.outage_scenarios) == {"15", "60"}
        _assert_coherent_quarter_payload(row.payloads["60"], row.payloads["15"], cap_mw=cap)

    # Confirm TOMORROW used the west-facing layout effective on TOMORROW rather than TODAY's east.
    today_payloads = by_day[TODAY].payloads
    tomorrow_payloads = by_day[TOMORROW].payloads
    assert today_payloads is not None
    assert tomorrow_payloads is not None
    today_h11 = today_payloads["15"]["intervals"][4 * 11 : 4 * 12]
    tomorrow_h11 = tomorrow_payloads["15"]["intervals"][4 * 11 : 4 * 12]
    # East-facing peaks earlier (declining across hour 11); west-facing ramps upward across hour 11.
    assert today_h11[0]["energy_mwh"] > today_h11[3]["energy_mwh"]
    assert tomorrow_h11[3]["energy_mwh"] > tomorrow_h11[0]["energy_mwh"]

    # Idempotent retry preserves identical rows.
    deliver_method_issue(job.pk)
    after_retry = list(MethodIssue.objects.filter(plant=morning.plant).order_by("target_date"))
    assert [row.pk for row in after_retry] == [row.pk for row in reloaded]
    assert [row.payloads for row in after_retry] == [row.payloads for row in reloaded]

    # Tenant isolation on 15-minute reads.
    client = Client()
    client.force_login(morning.system.member)
    url = (
        f"/api/tenants/{morning.system.tenant.pk}/regions/{morning.system.region.pk}"
        f"/plants/{morning.plant.pk}/forecast/"
    )
    own_resp = client.get(url, {"date": TOMORROW.isoformat(), "resolution_minutes": "15"})
    assert own_resp.status_code == 200
    assert own_resp.json()["result"]["resolution_minutes"] == 15
    assert len(own_resp.json()["result"]["intervals"]) == 96

    foreign_tenant = Tenant.objects.create(name="Other tenant")
    outsider = User.objects.create_user("quarter-outsider")
    Membership.objects.create(user=outsider, tenant=foreign_tenant, role=WorkspaceRole.ADMIN)
    client.force_login(outsider)
    assert (
        client.get(url, {"date": TOMORROW.isoformat(), "resolution_minutes": "15"}).status_code
        == 403
    )


def test_shadow_and_retrospective_issuance_write_coherent_quarters_and_keep_shadow_isolated(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    # 1. Shadow issuance writes coherent "15" alongside "60" while staying hidden from customers.
    morning_ref = datetime(2026, 12, 20, 5, 40, tzinfo=UTC)
    shadow_slot = datetime(2026, 12, 20, 10, 15, tzinfo=UTC)
    run_00z = datetime(2026, 12, 20, 0, 0, tzinfo=UTC)
    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch, at=morning_ref - 4 * DAY)
    mail_to(plant)
    recorded_access(monkeypatch, settings)
    now = morning_ref
    monkeypatch.setattr(timezone, "now", lambda: now)
    accept_any_record(monkeypatch)
    fake_version(monkeypatch, make_day=_subcap_day)
    for member in Member:
        for offset in (1, 2, 3):
            slot = morning_ref - offset * DAY
            hold_run(member, gate_run(member, slot), slot)
    weather_transport(monkeypatch, weather)

    def run_method(at: datetime) -> None:
        nonlocal now
        now = at
        broker = StubBroker()
        actors = register_actors(broker)
        try:
            outcome = dict(phases(actors, at))["method"]()
            assert not outcome.error
            deliveries: dict[str, Callable[[int], object]] = {
                METHOD_ISSUE.actor: deliver_method_issue,
                MORNING_WEATHER.actor: deliver_morning_opportunity,
            }
            queue = broker.queues[METHOD_ISSUE.queue]
            for _ in range(queue.qsize()):
                msg = Message.decode(queue.get_nowait())
                deliveries[msg.actor_name](msg.args[0])
        finally:
            broker.close()

    run_method(morning_ref)
    hold_run(Member.AIFS025, run_00z, shadow_slot - 5 * MINUTE)
    hold_run(Member.IFS025, run_00z, shadow_slot - 5 * MINUTE)
    run_method(shadow_slot)

    shadow_rows = list(
        MethodIssue.objects.filter(plant=plant, origin=MethodIssueOrigin.SHADOW).order_by(
            "target_date"
        )
    )
    assert len(shadow_rows) == 3
    for row in shadow_rows:
        assert row.payloads is not None
        assert row.outage_scenarios is not None
        assert set(row.payloads) == {"15", "60"}
        assert set(row.outage_scenarios) == {"15", "60"}
        _assert_coherent_quarter_payload(row.payloads["60"], row.payloads["15"], cap_mw=76.0)
    visible = issued_days(plant.pk, date(2026, 12, 20), date(2026, 12, 22), known_by=shadow_slot)
    assert all(entry.issue.origin == MethodIssueOrigin.LIVE for entry in visible.values())


def test_retrospective_issuance_writes_coherent_quarters(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.models import RetrospectiveRequest
    from pyracast.orchestration.reconcile import reconcile

    retro_system, retro_plant, facts = retrospective_plant(monkeypatch)
    CollectionJob.objects.update(status="succeeded")
    recorded_access(monkeypatch, settings)
    weather_transport(monkeypatch, weather)
    monkeypatch.setattr(timezone, "now", lambda: RETRO_NOW)
    fake_version(monkeypatch, make_day=_subcap_day)
    for member in Member:
        held_run(gate_run(member, RETRO_SLOT), fetched_at=RETRO_SLOT, member=member)
    request = start_retrospective(
        retro_system.admin,
        retro_system.region.pk,
        RETRO_DAY,
        RETRO_DAY,
        RETRO_TIMES,
        expected_facts=facts.pk,
        expected_capacity=capacity_of(retro_plant).pk,
        now=RETRO_NOW,
    )
    unit = request.units.get()
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert (unit.outcome, unit.reason) == ("computed", "")
    retro_issue = MethodIssue.objects.get(
        plant=retro_plant, target_date=RETRO_DAY, origin=MethodIssueOrigin.RETROSPECTIVE
    )
    assert retro_issue.payloads is not None
    assert retro_issue.outage_scenarios is not None
    assert set(retro_issue.payloads) == {"15", "60"}
    assert set(retro_issue.outage_scenarios) == {"15", "60"}
    _assert_coherent_quarter_payload(
        retro_issue.payloads["60"], retro_issue.payloads["15"], cap_mw=70.0
    )

    # Atomic replacement after a layout change writes a fresh coherent "15" payload.
    later = RETRO_NOW + timedelta(hours=1)
    monkeypatch.setattr(timezone, "now", lambda: later)
    record_capacity(
        retro_plant,
        (Row(1, HISTORY_FROM, 70.0, 92.0, arrays=WEST_FIXED),),
        actor=retro_system.admin,
        origin=CapacityOrigin.PLATFORM,
        recorded_at=later,
        revision=capacity_of(retro_plant).revision + 1,
    )
    reconcile(later)
    replacement_request = RetrospectiveRequest.objects.latest("pk")
    assert replacement_request.pk != request.pk
    replacement_unit = replacement_request.units.get()
    deliver_retrospective_unit(replacement_unit.pk)
    replacement_unit.refresh_from_db()
    assert (replacement_unit.outcome, replacement_unit.reason) == ("replaced", "")
    replaced = MethodIssue.objects.get(
        plant=retro_plant, target_date=RETRO_DAY, origin=MethodIssueOrigin.RETROSPECTIVE
    )
    assert replaced.pk != retro_issue.pk
    assert replaced.payloads is not None
    assert replaced.outage_scenarios is not None
    assert set(replaced.payloads) == {"15", "60"}
    assert set(replaced.outage_scenarios) == {"15", "60"}
    _assert_coherent_quarter_payload(replaced.payloads["60"], replaced.payloads["15"], cap_mw=70.0)
    assert replaced.payloads["15"] != retro_issue.payloads["15"]


@pytest.mark.parametrize("failure_stage", ["disaggregate", "scenario"])
def test_method_quarter_failure_is_isolated_and_preserves_hourly_issue_and_email(
    settings: LazySettings,
    failure_stage: str,
    caplog: pytest.LogCaptureFixture,
    stable_workbook: None,
) -> None:
    from copy import deepcopy

    from django.core.mail import EmailMultiAlternatives
    from django.core.management import call_command

    from pyracast.forecast_method import quarters as quarters_mod
    from pyracast.method_forecasts import payloads as payloads_mod
    from pyracast.plants.incident_forecasts import incident_scenario as original_scenario
    from tests.support.morning import build_morning
    from tests.support.weather_accounts import seed_services

    def _normalize_hourly(row: MethodIssue) -> tuple[date, dict[str, Any], dict[str, Any], Any]:
        assert row.payloads is not None
        assert row.outage_scenarios is not None
        payload = deepcopy(row.payloads["60"])
        assert payload["configuration"]["id"] == row.configuration_id
        payload["configuration"]["id"] = 1
        scenario = deepcopy(row.outage_scenarios["60"])
        assert scenario is not None
        scenario["incident_revision_ids"] = list(
            range(1, len(scenario["incident_revision_ids"]) + 1)
        )
        for idx, inc in enumerate(scenario["incidents"], 1):
            assert inc["declared_configuration_id"] == row.configuration_id
            inc["id"] = idx
            inc["incident_id"] = idx
            inc["revision_id"] = idx
            inc["declared_configuration_id"] = 1
        assert scenario["result"]["configuration"]["id"] == row.configuration_id
        scenario["result"]["configuration"]["id"] = 1
        scenario["result"]["provenance"]["incident_revision_ids"] = list(
            scenario["incident_revision_ids"]
        )
        return row.target_date, payload, scenario, row.steps

    def _run_morning(
        fault: str | None,
    ) -> tuple[
        list[tuple[date, dict[str, Any], dict[str, Any], Any]],
        tuple[str, str, str, bytes],
        list[str],
        int,
        int,
    ]:
        call_command("flush", verbosity=0, interactive=False)
        seed_services()
        mail.outbox.clear()
        with pytest.MonkeyPatch.context() as patch:
            scene = build_morning(patch, settings)
            # Ongoing stop ensures outage_scenarios["60"] is non-null in both clean and fault runs.
            scene.now = REFERENCE - HOUR
            save_incident(
                WorkspaceMember(scene.system.member),
                scene.system.tenant.pk,
                scene.system.region.pk,
                scene.plant.pk,
                kind="grid",
                title="Ongoing grid stop",
                notes="",
                starts_at=REFERENCE - HOUR,
                ends_at=None,
                effect="plant_stopped",
                stations_out=[],
                available_dc_mw=None,
            )
            scene.hold_previous()
            fake_version(patch)
            scene.cycle(REFERENCE + TICK, deliver=False)

            if fault == "disaggregate":

                def boom_disaggregate(*args: object, **kwargs: object) -> object:
                    raise RuntimeError("quarter math fault")

                patch.setattr(quarters_mod, "quarter_energies", boom_disaggregate)
            elif fault == "scenario":

                def boom_scenario(*args: Any, **kwargs: Any) -> Any:
                    if args[4] == 15:
                        raise RuntimeError("quarter scenario fault")
                    return original_scenario(*args, **kwargs)

                patch.setattr(payloads_mod, "incident_scenario", boom_scenario)

            caplog.clear()
            deliver_method_issue(scene.job().pk)
            rows = list(scene.rows())
            assert len(rows) == 3
            expected_keys = {"60"} if fault else {"15", "60"}
            configuration = scene.plant.current_configuration
            assert configuration is not None
            from pyracast.forecast_method.contract import PlantFacts, Site
            from pyracast.method_forecasts.payloads import power_payload
            from pyracast.plants.capacity import capacity_rows, covering
            from pyracast.plants.forecasting import configuration_payload
            from pyracast.plants.numerics import PowerInterval

            cap_rows = capacity_rows(capacity_of(scene.plant))
            plant_site = PlantFacts(
                Site(
                    float(scene.facts.latitude),
                    float(scene.facts.longitude),
                    float(scene.facts.altitude_m),
                ),
                configuration.timezone,
                (),
                (),
            )
            for row in rows:
                assert row.status == "issued"
                assert row.payloads is not None
                assert row.outage_scenarios is not None
                assert row.steps is not None
                assert set(row.payloads) == expected_keys
                assert set(row.outage_scenarios) == expected_keys
                if fault:
                    assert "15" not in row.payloads
                    assert "15" not in row.outage_scenarios
                    row_steps = tuple(
                        PowerInterval(
                            datetime.fromisoformat(step["start"]),
                            datetime.fromisoformat(step["end"]),
                            step["power_mw"],
                        )
                        for step in row.steps
                    )
                    row_cap = covering(cap_rows, row.target_date)
                    pure_60 = power_payload(
                        row_steps,
                        row.target_date,
                        plant_site,
                        row_cap,
                        60,
                        configuration.measurement_basis,
                    )
                    pure_60["model_version"] = row.version
                    pure_60["configuration"] = configuration_payload(configuration, row_cap)
                    pure_60["provenance"] = {
                        "series": row.version,
                        "slot_at": row.slot_at.isoformat(),
                        "issued_at": row.issued_at.isoformat(),
                        "members": list(row.diagnostics["members"]),
                    }
                    assert row.payloads["60"] == pure_60

            logged = [
                record.getMessage()
                for record in caplog.records
                if "method_quarter_payload_failed" in record.getMessage()
            ]
            when = REFERENCE + 20 * MINUTE
            scene.cycle(when)
            delivery = NotificationDelivery.objects.get(
                schedule__region_id=scene.system.region.pk, scheduled_for=when
            )
            assert process_notification(delivery.pk, when)
            assert len(mail.outbox) == 1
            message = mail.outbox[0]
            assert isinstance(message, EmailMultiAlternatives)
            ((html, mimetype),) = message.alternatives
            assert mimetype == "text/html"
            assert isinstance(html, str)
            ((_, workbook_bytes, _),) = message.attachments
            assert isinstance(workbook_bytes, bytes)
            link = f"/app/w/{scene.system.tenant.pk}/plants/{scene.system.region.pk}/"
            email_bundle = (
                str(message.subject),
                message.body.replace(link, "/app/w/1/plants/1/"),
                html.replace(link, "/app/w/1/plants/1/"),
                workbook_bytes,
            )

            client = Client()
            client.force_login(scene.system.member)
            resp = client.get(
                f"/api/tenants/{scene.system.tenant.pk}/regions/{scene.system.region.pk}"
                f"/plants/{scene.plant.pk}/forecast/",
                {"date": TOMORROW.isoformat(), "resolution_minutes": "15"},
            )
            assert resp.status_code == 200
            served_minutes = int(resp.json()["result"]["resolution_minutes"])
            return (
                [_normalize_hourly(row) for row in rows],
                email_bundle,
                logged,
                scene.plant.pk,
                served_minutes,
            )

    clean_hourly, clean_email, clean_logs, _, clean_served = _run_morning(None)
    assert clean_logs == []
    assert clean_served == 15

    faulted_hourly, faulted_email, faulted_logs, faulted_plant_id, faulted_served = _run_morning(
        failure_stage
    )
    assert faulted_hourly == clean_hourly
    assert faulted_email == clean_email
    assert len(faulted_logs) == 3
    assert all(f"plant_id={faulted_plant_id}" in message for message in faulted_logs)
    assert faulted_served == 60


@pytest.mark.parametrize("defect", ["missing_dated_facts", "mismatched_cap"])
def test_figures_isolates_missing_dated_facts_and_mismatched_cap(
    monkeypatch: pytest.MonkeyPatch,
    defect: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from pyracast.forecast_method.contract import DatedFacts, DatedLayout, PlantFacts, Site
    from pyracast.forecast_method.method import OPEN_BLEND_V2_TRACKER
    from pyracast.method_forecasts.payloads import figures
    from tests.support.method_issues import VERSION

    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    plant.refresh_from_db()
    configuration = plant.current_configuration
    assert configuration is not None
    day = date(2026, 11, 29)
    start, _ = local_day_bounds(day, configuration.timezone)
    day_forecast = DayForecast(
        day=day,
        status="issued",
        members_used=(Member.ICON_GLOBAL, Member.GFS),
        hours=tuple(
            HourForecast(start + timedelta(hours=h), 20.0 if 9 <= h < 15 else 0.0, "blend")
            for h in range(24)
        ),
        diagnostics=DayDiagnostics({}, {}, 120.0, 400, 30),
        stages=None,
    )
    if defect == "missing_dated_facts":
        plant_facts = PlantFacts(
            Site(configuration.latitude, configuration.longitude, 1000.0),
            configuration.timezone,
            (),
            (),
        )
    else:
        plant_facts = PlantFacts(
            Site(configuration.latitude, configuration.longitude, 1000.0),
            configuration.timezone,
            (DatedFacts(HISTORY_FROM, 92.0, 55.0),),
            (DatedLayout(HISTORY_FROM, (OPEN_BLEND_V2_TRACKER,)),),
        )

    caplog.clear()
    built = figures(
        day_forecast,
        plant_facts,
        Row(1, HISTORY_FROM, 70.0, 92.0),
        configuration,
        VERSION,
        start,
        start,
        label=start,
    )
    payloads = built["payloads"]
    outage_scenarios = built["outage_scenarios"]
    assert isinstance(payloads, dict)
    assert isinstance(outage_scenarios, dict)
    assert set(payloads) == {"60"}
    assert set(outage_scenarios) == {"60"}
    assert any("method_quarter_payload_failed" in r.getMessage() for r in caplog.records)


def test_quarters_keep_to_the_inverter_ac_that_an_outage_leaves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.forecast_method.contract import DatedFacts, DatedLayout, PlantFacts, Site
    from pyracast.forecast_method.method import OPEN_BLEND_V2_TRACKER
    from pyracast.method_forecasts.payloads import figures
    from pyracast.shared_correction.base_record import InverterAcInService

    _, plant = neutral_plant(monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None
    day = date(2026, 12, 11)
    start, _ = local_day_bounds(day, configuration.timezone)
    noon = start + timedelta(hours=12)
    forecast_day = DayForecast(
        day=day,
        status="issued",
        members_used=(Member.ICON_GLOBAL, Member.GFS),
        hours=tuple(
            HourForecast(start + timedelta(hours=h), 5.0 if 8 <= h < 17 else 0.0, "blend")
            for h in range(24)
        ),
        diagnostics=DayDiagnostics({}, {}, 45.0, 400, 30),
        stages=None,
    )
    plant_facts = PlantFacts(
        Site(configuration.latitude, configuration.longitude, 1000.0),
        configuration.timezone,
        (DatedFacts(HISTORY_FROM, 92.0, 55.0),),
        (DatedLayout(HISTORY_FROM, (OPEN_BLEND_V2_TRACKER,)),),
    )

    def quarter_powers(*inverter_ac: InverterAcInService) -> list[float]:
        payloads: Any = figures(
            forecast_day,
            plant_facts,
            Row(1, HISTORY_FROM, 55.0, 92.0),
            configuration,
            "open-blend-v5",
            start,
            start,
            label=start,
            inverter_ac=inverter_ac,
        )["payloads"]
        energies = [item["energy_mwh"] for item in payloads["15"]["intervals"]]
        for hour, item in enumerate(payloads["60"]["intervals"]):
            assert sum(energies[4 * hour : 4 * hour + 4]) == pytest.approx(item["energy_mwh"])
        return [4 * energy for energy in energies]

    whole = quarter_powers()
    assert max(whole[:48]) > 5.0
    assert max(whole[48:]) > 5.0
    until_noon = quarter_powers(InverterAcInService(start, 5.0), InverterAcInService(noon, None))
    assert max(until_noon[:48]) <= 5.0
    assert until_noon[48:] == whole[48:]
