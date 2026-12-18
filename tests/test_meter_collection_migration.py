from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import httpx
import pytest
from django.apps.registry import Apps
from django.db import connection, transaction
from django.utils import timezone
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.epias import AUTH_URL, BASE_URL, TIMEZONE, EpiasClient, canonical_decimal
from pyracast.hosted_weather.models import HostedRun
from pyracast.metering import acquisition
from pyracast.metering import client as market_client
from pyracast.metering.jobs import pending_epias_ids, run_epias_job
from pyracast.metering.market_calendar import entry_floor, horizon
from pyracast.metering.models import (
    DirectoryRefresh,
    EpiasCollectionJob,
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasMeterEvidence,
    EpiasSnapshot,
    MarketAccount,
    MeterCollection,
    MeterEdition,
    MeterIncident,
    MeterPeriod,
    MeterPublication,
    MeterReceipt,
    MeterRequest,
    MeterRequirement,
    MeterSubscription,
    MeterTransmission,
    MeterWithdrawal,
    PlantCodeProposal,
    ScheduleDiscoveryJob,
)
from pyracast.metering.subscriptions import project_held
from pyracast.orchestration.dispatcher import dispatch_epias
from pyracast.orchestration.kinds import MARKET_KINDS, METER_ACQUISITION, METERING, register_actors
from pyracast.plants.models import (
    MeasurementBasis,
    Plant,
    PlantCapacity,
    PlantCapacityArray,
    PlantCapacityRow,
    PlantConfiguration,
)
from pyracast.regions.models import Region
from tests.support.domain import System
from tests.support.epias import PASSWORD, TICKET, USERNAME
from tests.support.hosted_weather import FIXED_DAY, POINT, seed_hosted_run
from tests.support.migrations import (
    forward,
    historical_create,
    historical_rows,
    legacy_system,
    migrate_schema,
)

pytestmark = pytest.mark.django_db(transaction=True)

PRE_CUTOVER = (("metering", "0024_official_publications"),)
DAY = timedelta(days=1)
RT = "realtime_generation"
ST = "settlement_injection"
LIVE_EIC = "40X000000000010A"
FALLBACK_EIC = "40X000000000011B"
SUSPENDED_EIC = "40X000000000012C"
BINNED_EIC = "40X000000000013D"
PROPOSAL_EIC = "40X000000000014E"
RT_ONLY_EIC = "40X000000000015F"
UNESTABLISHED_EIC = "40X000000000016G"
MISMATCH_EIC = "40X000000000017H"


def _sha(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _day_hours(day: date, value: str, *, hours: int = 24) -> list[dict[str, object]]:
    start = datetime.combine(day, time.min, TIMEZONE)
    return [
        {
            "period_start": (start + timedelta(hours=h)).isoformat(),
            "period_end": (start + timedelta(hours=h + 1)).isoformat(),
            "hour": f"{h:02}:00",
            "total_mwh": value,
            "sun_mwh": None,
            "total_present": True,
            "sun_present": False,
            "echoed_identifier": None,
        }
        for h in range(hours)
    ]


def _snapshot_readings(day: date, value: str, *, hours: int = 24) -> list[dict[str, object]]:
    start = datetime.combine(day, time.min, TIMEZONE)
    return [
        {
            "provider_timestamp": (start + timedelta(hours=h)).isoformat(),
            "hour": f"{h:02}:00",
            "period_start": (start + timedelta(hours=h)).isoformat(),
            "period_end": (start + timedelta(hours=h + 1)).isoformat(),
            "total_mwh": value,
            "sun_mwh": None,
        }
        for h in range(hours)
    ]


def _create_plant(
    apps: Apps,
    system: System,
    *,
    name: str,
    latitude: float = POINT.latitude,
    longitude: float = POINT.longitude,
    status: str = "approved",
    approved_at: datetime | None = None,
    deleted_at: datetime | None = None,
    production_start: date = date(2024, 1, 1),
) -> tuple[Any, Any, Any]:
    region = historical_create(
        apps,
        Region,
        tenant_id=system.tenant.pk,
        name=f"{name} region",
        latitude=latitude,
        longitude=longitude,
        timezone=TIMEZONE.key,
        status=status,
        revision=1,
        approved_revision=1 if status == "approved" else None,
        approved_at=approved_at if status == "approved" else None,
        deleted_at=deleted_at,
    )
    plant = historical_create(apps, Plant, region_id=region.pk, name=name)
    config = historical_rows(apps, PlantConfiguration).create(
        plant_id=plant.pk,
        region_id=region.pk,
        binding_id=None,
        created_by_id=system.member.pk,
        revision=1,
        region_revision=1,
        latitude=latitude,
        longitude=longitude,
        timezone=TIMEZONE.key,
        production_start=production_start,
        measurement_basis=MeasurementBasis.NET_EXPORT,
    )
    historical_rows(apps, Plant).filter(pk=plant.pk).update(current_configuration_id=config.pk)
    with transaction.atomic():
        capacity = historical_rows(apps, PlantCapacity).create(
            plant_id=plant.pk,
            revision=1,
            recorded_at=approved_at or datetime(2024, 1, 1, tzinfo=UTC),
            actor_id=system.member.pk,
            origin="workspace",
        )
        row = historical_rows(apps, PlantCapacityRow).create(
            capacity_id=capacity.pk,
            entry=1,
            first_day=production_start,
            export_limit_mw=10.0,
            dc_capacity_mw=12.0,
        )
        historical_rows(apps, PlantCapacityArray).create(
            row_id=row.pk,
            position=1,
            dc_share=Decimal("1"),
            placement="ground",
            mount="fixed",
            tilt=25.0,
            azimuth=180.0,
        )
    return region, plant, config


def _create_connection(
    apps: Apps,
    system: System,
    plant_id: int,
    *,
    eic: str,
    realtime_id: int,
    settlement_id: int | None,
    connected_at: datetime,
    enabled: bool = True,
    revision: int = 2,
    meter_period_start: int = 1,
) -> tuple[Any, Any]:
    link = historical_create(
        apps,
        EpiasConnection,
        plant_id=plant_id,
        provider_plant_id=realtime_id,
        settlement_plant_id=settlement_id,
        eic=eic,
        name=f"Plant {realtime_id}",
        enabled=enabled,
        revision=revision,
        connected_by_id=system.admin.pk,
    )
    latest_rev = None
    for rev_num in range(1, revision + 1):
        at = connected_at + timedelta(hours=rev_num - 1)
        rev = historical_create(
            apps,
            EpiasConnectionRevision,
            connection_id=link.pk,
            revision=rev_num,
            provider_plant_id=realtime_id,
            eic=eic,
            connected_at=at,
            meter_period_start=meter_period_start if rev_num >= meter_period_start else rev_num,
            code_run_start=1,
        )
        outcome = (
            "established" if (rev_num == revision and settlement_id is not None) else "unknown"
        )
        historical_create(
            apps,
            EpiasMeterEvidence,
            connection_id=link.pk,
            connection_revision_id=rev.pk,
            entry_kind="opening",
            source="activation",
            outcome=outcome,
            settlement_plant_id=settlement_id if outcome == "established" else None,
            settlement_candidates=[],
            observed_at=at,
            effective_at=at,
            known_at=at,
        )
        latest_rev = rev
    return link, latest_rev


def _seed_publication(
    apps: Apps,
    *,
    kind: str,
    eic: str,
    provider_id: int,
    start_day: date,
    end_day: date,
    at: datetime,
    value: str = "1.5",
    hours_per_day: int = 24,
    publish: bool = True,
    existing_edition: Any | None = None,
) -> tuple[Any, Any, Any | None]:
    period_start = datetime.combine(start_day, time.min, TIMEZONE).astimezone(UTC)
    period_end = datetime.combine(end_day + DAY, time.min, TIMEZONE).astimezone(UTC)
    endpoint = "injection-quantity" if kind == ST else "realtime-generation"
    request = historical_create(
        apps,
        MeterRequest,
        request_uuid=uuid4(),
        product=kind,
        market_zone=TIMEZONE.key,
        endpoint=f"{BASE_URL}/{endpoint}",
        provider_identifier=provider_id,
        wire_start_day=start_day,
        wire_end_day=end_day,
        period_start=period_start,
        period_end=period_end,
        normalization_contract="hour-start-istanbul-v1",
        eic=eic,
        directory_matched_at=at if eic else None,
        directory_edition_ref="edition:1" if eic else "",
        requested_at=at,
    )
    if existing_edition is not None:
        edition = existing_edition
    else:
        readings: list[dict[str, object]] = []
        raw_items: list[dict[str, object]] = []
        day_completeness: dict[str, dict[str, object]] = {}
        canonical_val = canonical_decimal(Decimal(value))
        expected_hours = 0
        reported_hours = 0
        cur = start_day
        while cur <= end_day:
            day_rows = _day_hours(cur, canonical_val, hours=hours_per_day)
            readings.extend(day_rows)
            for row in day_rows:
                raw_items.append(
                    {
                        "date": row["period_start"],
                        "hour": row["hour"],
                        "total": float(value),
                        "sun": None,
                    }
                )
            expected_hours += 24
            reported_hours += hours_per_day
            day_completeness[str(cur)] = {
                "expected_hours": 24,
                "reported_hours": hours_per_day,
                "complete": hours_per_day == 24,
            }
            cur += DAY
        content_sha = _sha(
            {
                "provider": "epias",
                "product": kind,
                "market_zone": TIMEZONE.key,
                "provider_identifier": provider_id,
                "period_start": period_start.astimezone(UTC).isoformat(),
                "period_end": period_end.astimezone(UTC).isoformat(),
                "normalization_contract": "hour-start-istanbul-v1",
                "energy_unit": "MWh",
                "readings": readings,
            }
        )
        edition = historical_create(
            apps,
            MeterEdition,
            product=kind,
            market_zone=TIMEZONE.key,
            provider_identifier=provider_id,
            wire_start_day=start_day,
            wire_end_day=end_day,
            period_start=period_start,
            period_end=period_end,
            normalization_contract="hour-start-istanbul-v1",
            edition_key=f"content:{content_sha}",
            supplied_revision="",
            content_sha256=content_sha,
            readings=readings,
            raw_items=raw_items,
            expected_hours=expected_hours,
            reported_hours=reported_hours,
            period_complete=reported_hours == expected_hours,
            day_completeness=day_completeness,
            first_acquired_at=at,
        )
    receipt = historical_create(
        apps,
        MeterReceipt,
        request_id=request.pk,
        outcome="admitted",
        edition_id=edition.pk,
        acquired_at=at,
        recorded_at=at,
        http_status=200,
    )
    publication = None
    if publish:
        publication = historical_rows(apps, MeterPublication).get_or_create(
            edition_id=edition.pk,
            defaults={"receipt_id": receipt.pk, "available_at": at},
        )[0]
    return edition, receipt, publication


def test_cutover_migrates_eligible_connections_reconciles_legacy_work_and_preserves_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cutover_now = datetime(2026, 12, 10, 11, 0, tzinfo=UTC)
    cutover_day = cutover_now.astimezone(TIMEZONE).date()
    rt_entry_at = datetime(2026, 10, 31, 10, 0, tzinfo=UTC)
    st_entry_at = datetime(2026, 11, 15, 10, 0, tzinfo=UTC)
    fallback_connected_at = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)

    equal_day = cutover_day - 5 * DAY
    corrected_day = cutover_day - 6 * DAY
    partial_day = cutover_day - 7 * DAY
    held_partial_day = cutover_day - 8 * DAY
    held_empty_day = cutover_day - 9 * DAY
    withdrawn_day = cutover_day - 10 * DAY
    older_held_day = cutover_day - 95 * DAY
    held_month = horizon(cutover_day, settlement=True)[0]

    monkeypatch.setattr(timezone, "now", lambda: cutover_now)
    seed_hosted_run(
        model="icon_global",
        kind="fixed_24h",
        first_hour=FIXED_DAY,
        hour_count=24,
        latitude=POINT.latitude,
        longitude=POINT.longitude,
        mode="free",
        cell_latitude=POINT.latitude,
        cell_longitude=POINT.longitude,
        elevation_m=1000.0,
        ghi=[400.0] * 24,
        dni=[500.0] * 24,
        dhi=[100.0] * 24,
        temperature_2m=[15.0] * 24,
        wind_speed_10m=[2.0] * 24,
        request={"endpoint": "https://api.open-meteo.com/v1/forecast", "weight": 1},
        fetched_at=cutover_now - 2 * DAY,
        version=1,
        sha256="a" * 64,
    )
    weather_before = list(HostedRun.objects.order_by("pk").values())

    try:
        old = migrate_schema(*PRE_CUTOVER)
        system = legacy_system(old)
        _, live_plant, live_config = _create_plant(
            old, system, name="Live tracker", approved_at=rt_entry_at - 4 * DAY
        )
        _, fallback_plant, _ = _create_plant(
            old,
            system,
            name="Fallback tracker",
            latitude=38.0,
            longitude=34.0,
            approved_at=fallback_connected_at - DAY,
        )
        _, suspended_plant, _ = _create_plant(
            old,
            system,
            name="Suspended lab",
            latitude=37.0,
            longitude=33.0,
            status="suspended",
        )
        _, binned_plant, _ = _create_plant(
            old,
            system,
            name="Binned lab",
            status="suspended",
            deleted_at=cutover_now - DAY,
        )
        _, rt_only_plant, _ = _create_plant(
            old,
            system,
            name="Realtime only",
            latitude=36.0,
            longitude=32.0,
            approved_at=rt_entry_at - DAY,
        )
        _, unestablished_plant, _ = _create_plant(
            old,
            system,
            name="Unestablished settlement",
            latitude=35.0,
            longitude=31.0,
            approved_at=rt_entry_at - DAY,
        )
        _, mismatch_plant, _ = _create_plant(
            old,
            system,
            name="Head mismatch",
            latitude=34.0,
            longitude=30.0,
            approved_at=rt_entry_at - DAY,
        )

        live_link, _ = _create_connection(
            old,
            system,
            live_plant.pk,
            eic=LIVE_EIC,
            realtime_id=710,
            settlement_id=90567,
            connected_at=rt_entry_at - 3 * DAY,
            revision=2,
            meter_period_start=1,
        )
        fallback_link, _ = _create_connection(
            old,
            system,
            fallback_plant.pk,
            eic=FALLBACK_EIC,
            realtime_id=711,
            settlement_id=90568,
            connected_at=fallback_connected_at,
            revision=2,
            meter_period_start=1,
        )
        _create_connection(
            old,
            system,
            suspended_plant.pk,
            eic=SUSPENDED_EIC,
            realtime_id=712,
            settlement_id=90569,
            connected_at=rt_entry_at,
            revision=1,
            meter_period_start=1,
        )
        _create_connection(
            old,
            system,
            binned_plant.pk,
            eic=BINNED_EIC,
            realtime_id=713,
            settlement_id=None,
            connected_at=rt_entry_at,
            enabled=False,
            revision=1,
            meter_period_start=1,
        )
        rt_only_link, _ = _create_connection(
            old,
            system,
            rt_only_plant.pk,
            eic=RT_ONLY_EIC,
            realtime_id=715,
            settlement_id=None,
            connected_at=rt_entry_at,
            revision=1,
            meter_period_start=1,
        )
        unestablished_link, unestablished_rev = _create_connection(
            old,
            system,
            unestablished_plant.pk,
            eic=UNESTABLISHED_EIC,
            realtime_id=716,
            settlement_id=None,
            connected_at=rt_entry_at,
            revision=1,
            meter_period_start=1,
        )
        historical_rows(old, EpiasConnection).filter(pk=unestablished_link.pk).update(
            settlement_plant_id=90570
        )
        assert unestablished_rev is not None
        mismatch_link, _ = _create_connection(
            old,
            system,
            mismatch_plant.pk,
            eic=MISMATCH_EIC,
            realtime_id=717,
            settlement_id=None,
            connected_at=rt_entry_at,
            revision=1,
            meter_period_start=1,
        )
        historical_rows(old, EpiasConnection).filter(pk=mismatch_link.pk).update(
            provider_plant_id=718
        )
        proposal = historical_create(
            old,
            PlantCodeProposal,
            plant_id=binned_plant.pk,
            eic=PROPOSAL_EIC,
            origin="platform",
            proposed_by_id=system.admin.pk,
            proposed_at=cutover_now - DAY,
            outcome="matched",
            provider_plant_id=714,
            epias_name="Proposal plant",
            available_at=cutover_now - DAY,
            looked_up_at=cutover_now - DAY,
        )

        rt_identity = {"id": 710, "eic": LIVE_EIC, "name": "Plant 710", "short_name": ""}
        st_identity = {"id": 90567, "eic": LIVE_EIC, "name": "Plant 710", "short_name": ""}

        def make_job(**values: object) -> Any:
            return historical_create(
                old,
                EpiasCollectionJob,
                plant_id=live_plant.pk,
                connection_id=live_link.pk,
                configuration_id=live_config.pk,
                **values,
            )

        rt_earliest = make_job(
            connection_revision=1,
            source_kind=RT,
            provider_plant=rt_identity,
            target_date=equal_day,
            scheduled_for=rt_entry_at,
            available_at=rt_entry_at,
            status="succeeded",
            attempts=1,
        )
        rt_corrected_job = make_job(
            connection_revision=2,
            source_kind=RT,
            provider_plant=rt_identity,
            target_date=corrected_day,
            scheduled_for=rt_entry_at + 10 * DAY,
            available_at=rt_entry_at + 10 * DAY,
            status="succeeded",
            attempts=1,
        )
        rt_partial_job = make_job(
            connection_revision=2,
            source_kind=RT,
            provider_plant=rt_identity,
            target_date=partial_day,
            scheduled_for=rt_entry_at + 11 * DAY,
            available_at=rt_entry_at + 11 * DAY,
            status="awaiting_publication",
            attempts=1,
        )
        st_earliest = make_job(
            connection_revision=2,
            source_kind=ST,
            provider_plant=st_identity,
            target_date=held_month[0],
            period_end_day=held_month[1],
            scheduled_for=st_entry_at,
            available_at=st_entry_at,
            status="succeeded",
            attempts=1,
        )
        pending_job = make_job(
            connection_revision=2,
            source_kind=RT,
            provider_plant=rt_identity,
            target_date=cutover_day - 2 * DAY,
            scheduled_for=cutover_now - timedelta(hours=3),
            available_at=cutover_now - timedelta(hours=3),
            status="pending",
            dispatched_at=cutover_now - timedelta(minutes=2),
        )
        failed_job = make_job(
            connection_revision=2,
            source_kind=RT,
            provider_plant=rt_identity,
            target_date=cutover_day - 3 * DAY,
            scheduled_for=cutover_now - 2 * DAY,
            available_at=cutover_now - 2 * DAY,
            status="failed",
            attempts=3,
            last_error="epias_provider_failure",
        )
        inflight_request = historical_create(
            old,
            MeterRequest,
            request_uuid=uuid4(),
            product=RT,
            market_zone=TIMEZONE.key,
            endpoint=f"{BASE_URL}/realtime-generation",
            provider_identifier=710,
            wire_start_day=cutover_day - 4 * DAY,
            wire_end_day=cutover_day - 4 * DAY,
            period_start=datetime.combine(cutover_day - 4 * DAY, time.min, TIMEZONE).astimezone(
                UTC
            ),
            period_end=datetime.combine(cutover_day - 3 * DAY, time.min, TIMEZONE).astimezone(UTC),
            normalization_contract="hour-start-istanbul-v1",
            eic=LIVE_EIC,
            directory_matched_at=cutover_now - DAY,
            directory_edition_ref="edition:1",
            requested_at=cutover_now - timedelta(minutes=5),
        )
        lease = uuid4()
        running_job = make_job(
            connection_revision=2,
            source_kind=RT,
            provider_plant=rt_identity,
            target_date=cutover_day - 4 * DAY,
            scheduled_for=cutover_now - timedelta(minutes=5),
            available_at=cutover_now - timedelta(minutes=5),
            status="running",
            attempts=1,
            lease_token=lease,
            lease_expires_at=cutover_now + timedelta(minutes=5),
            dispatched_at=cutover_now - timedelta(minutes=5),
            active_meter_request_id=inflight_request.pk,
        )

        pause_until = cutover_now + timedelta(minutes=20)
        historical_rows(old, MarketAccount).update_or_create(
            pk=1,
            defaults={
                "kind": "collect_epias",
                "work_id": running_job.pk,
                "lease_token": lease,
                "lease_expires_at": cutover_now + timedelta(minutes=5),
                "reserved_until": None,
                "provider_pause_until": pause_until,
                "last_call": "realtime_generation",
                "last_call_status": "429",
            },
        )

        # Pre-cutover snapshots: equal ("1.50"), corrected ("1.5" vs "2.5"), and partial.
        equal_snap = historical_create(
            old,
            EpiasSnapshot,
            job_id=rt_earliest.pk,
            attempt=1,
            connection_id=live_link.pk,
            configuration_id=live_config.pk,
            target_date=equal_day,
            source_kind=RT,
            provider_plant=rt_identity,
            endpoint=f"{BASE_URL}/realtime-generation",
            collected_at=rt_entry_at,
            available_at=rt_entry_at,
            raw_payload={"items": [], "page": {"number": 1}},
            readings=_snapshot_readings(equal_day, "1.50", hours=24),
            content_sha256="1" * 64,
            complete=True,
        )
        corrected_snap = historical_create(
            old,
            EpiasSnapshot,
            job_id=rt_corrected_job.pk,
            attempt=1,
            connection_id=live_link.pk,
            configuration_id=live_config.pk,
            target_date=corrected_day,
            source_kind=RT,
            provider_plant=rt_identity,
            endpoint=f"{BASE_URL}/realtime-generation",
            collected_at=rt_entry_at + 10 * DAY,
            available_at=rt_entry_at + 10 * DAY,
            raw_payload={"items": []},
            readings=_snapshot_readings(corrected_day, "1.5", hours=24),
            content_sha256="2" * 64,
            complete=True,
        )
        partial_snap = historical_create(
            old,
            EpiasSnapshot,
            job_id=rt_partial_job.pk,
            attempt=1,
            connection_id=live_link.pk,
            configuration_id=live_config.pk,
            target_date=partial_day,
            source_kind=RT,
            provider_plant=rt_identity,
            endpoint=f"{BASE_URL}/realtime-generation",
            collected_at=rt_entry_at + 11 * DAY,
            available_at=rt_entry_at + 11 * DAY,
            raw_payload={"items": []},
            readings=_snapshot_readings(partial_day, "1.5", hours=12),
            content_sha256="3" * 64,
            complete=False,
        )

        pub_at = cutover_now - DAY
        _, equal_receipt, _ = _seed_publication(
            old,
            kind=RT,
            eic=LIVE_EIC,
            provider_id=710,
            start_day=equal_day,
            end_day=equal_day,
            at=pub_at,
            value="1.5",
        )
        _, corrected_receipt, _ = _seed_publication(
            old,
            kind=RT,
            eic=LIVE_EIC,
            provider_id=710,
            start_day=corrected_day,
            end_day=corrected_day,
            at=pub_at,
            value="2.5",
        )
        _, partial_day_receipt, _ = _seed_publication(
            old,
            kind=RT,
            eic=LIVE_EIC,
            provider_id=710,
            start_day=partial_day,
            end_day=partial_day,
            at=pub_at,
            value="1.5",
        )
        _, held_partial_receipt, _ = _seed_publication(
            old,
            kind=RT,
            eic=LIVE_EIC,
            provider_id=710,
            start_day=held_partial_day,
            end_day=held_partial_day,
            at=pub_at,
            value="1.5",
            hours_per_day=12,
        )
        _, held_empty_receipt, _ = _seed_publication(
            old,
            kind=RT,
            eic=LIVE_EIC,
            provider_id=710,
            start_day=held_empty_day,
            end_day=held_empty_day,
            at=pub_at,
            value="1.5",
            hours_per_day=0,
        )
        _, older_held_receipt, _ = _seed_publication(
            old,
            kind=RT,
            eic=LIVE_EIC,
            provider_id=710,
            start_day=older_held_day,
            end_day=older_held_day,
            at=pub_at,
            value="1.5",
        )
        withdrawn_edition, _, _ = _seed_publication(
            old,
            kind=RT,
            eic=LIVE_EIC,
            provider_id=710,
            start_day=withdrawn_day,
            end_day=withdrawn_day,
            at=pub_at,
            value="1.5",
        )
        historical_create(
            old,
            MeterWithdrawal,
            edition_id=withdrawn_edition.pk,
            starts_at=withdrawn_edition.period_start,
            ends_at=withdrawn_edition.period_end,
            notice_reference="withdrawn-before-cutover",
            notice_sha256="9" * 64,
            reason="Cancelled",
            effective_at=cutover_now - timedelta(hours=1),
            recorded_by_id=system.admin.pk,
        )
        _, held_month_receipt, _ = _seed_publication(
            old,
            kind=ST,
            eic=LIVE_EIC,
            provider_id=90567,
            start_day=held_month[0],
            end_day=held_month[1],
            at=pub_at,
            value="1.5",
        )

        legacy_job_ids = list(
            historical_rows(old, EpiasCollectionJob).order_by("pk").values_list("pk", flat=True)
        )
        closed_before = {
            row["id"]: row
            for row in historical_rows(old, EpiasCollectionJob)
            .filter(pk__in=[rt_earliest.pk, rt_corrected_job.pk, st_earliest.pk, failed_job.pk])
            .values()
        }
        snapshots_before = list(historical_rows(old, EpiasSnapshot).order_by("pk").values())
        connection_count_before = historical_rows(old, EpiasConnection).count()

        forward()

        # Three real validated PostgreSQL foreign keys pointing to metering_meterreceipt.
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT t.relname, a.attname
                FROM pg_constraint k
                JOIN pg_class t ON t.oid = k.conrelid
                JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = k.conkey[1]
                WHERE k.contype = 'f'
                  AND k.confrelid = 'metering_meterreceipt'::regclass
                  AND k.convalidated
                """
            )
            receipt_fks = set(cursor.fetchall())
        assert {
            ("metering_meterperiod", "latest_receipt_id"),
            ("metering_metertransmission", "stored_receipt_id"),
            ("metering_epiascollectionjob", "receipt_id"),
        } <= receipt_fks

        # Only eligible verified active connections open collections and subscriptions.
        assert EpiasConnection.objects.count() == connection_count_before
        assert PlantCodeProposal.objects.get(pk=proposal.pk).retired_at is None
        assert not MeterTransmission.objects.exists()
        assert not MeterIncident.objects.exists()
        assert set(
            MeterCollection.objects.values_list("source_kind", "eic", "provider_plant_id", "status")
        ) == {
            (RT, LIVE_EIC, 710, "active"),
            (ST, LIVE_EIC, 90567, "active"),
            (RT, FALLBACK_EIC, 711, "active"),
            (ST, FALLBACK_EIC, 90568, "active"),
            (RT, RT_ONLY_EIC, 715, "active"),
            (RT, UNESTABLISHED_EIC, 716, "active"),
        }
        assert not MeterSubscription.objects.filter(
            plant_id__in=[suspended_plant.pk, binned_plant.pk, mismatch_plant.pk]
        ).exists()
        assert not MeterSubscription.objects.filter(
            connection_id__in=[rt_only_link.pk, unestablished_link.pk], source_kind=ST
        ).exists()

        # Recorded entry floors and both fallbacks.
        live_rt_sub = MeterSubscription.objects.get(connection_id=live_link.pk, source_kind=RT)
        live_st_sub = MeterSubscription.objects.get(connection_id=live_link.pk, source_kind=ST)
        fb_rt_sub = MeterSubscription.objects.get(connection_id=fallback_link.pk, source_kind=RT)
        fb_st_sub = MeterSubscription.objects.get(connection_id=fallback_link.pk, source_kind=ST)

        rt_day = rt_entry_at.astimezone(TIMEZONE).date()
        st_day = st_entry_at.astimezone(TIMEZONE).date()
        fb_rt_day = fallback_connected_at.astimezone(TIMEZONE).date()
        assert (
            live_rt_sub.entered_at,
            live_rt_sub.entry_market_day,
            live_rt_sub.entry_floor_day,
            live_rt_sub.meter_period_start,
            live_rt_sub.active,
        ) == (rt_entry_at, rt_day, entry_floor(rt_day, settlement=False), 1, True)
        assert (
            live_st_sub.entered_at,
            live_st_sub.entry_market_day,
            live_st_sub.entry_floor_day,
            live_st_sub.meter_period_start,
            live_st_sub.active,
        ) == (st_entry_at, st_day, entry_floor(st_day, settlement=True), 1, True)
        assert (
            fb_rt_sub.entered_at,
            fb_rt_sub.entry_market_day,
            fb_rt_sub.entry_floor_day,
        ) == (fallback_connected_at, fb_rt_day, entry_floor(fb_rt_day, settlement=False))
        assert (
            fb_st_sub.entered_at,
            fb_st_sub.entry_market_day,
            fb_st_sub.entry_floor_day,
        ) == (cutover_now, cutover_day, entry_floor(cutover_day, settlement=True))

        # Held promoted periods seed receipts with zero requirements; withdrawn/cold get initial.
        live_rt_feed = live_rt_sub.collection
        held_expected = {
            equal_day: (equal_receipt.pk, "complete", 0),
            corrected_day: (corrected_receipt.pk, "complete", 0),
            partial_day: (partial_day_receipt.pk, "complete", 0),
            held_partial_day: (held_partial_receipt.pk, "partial", 12),
            held_empty_day: (held_empty_receipt.pk, "empty", 24),
            older_held_day: (older_held_receipt.pk, "complete", 0),
        }
        assert MeterPeriod.objects.filter(collection=live_rt_feed).count() == 91
        for day, (receipt_id, coverage, missing) in held_expected.items():
            period = MeterPeriod.objects.get(collection=live_rt_feed, period_start=day)
            assert (period.latest_receipt_id, period.coverage_state, period.missing_hours) == (
                receipt_id,
                coverage,
                missing,
            )
            assert not MeterRequirement.objects.filter(period=period).exists()
        withdrawn_period = MeterPeriod.objects.get(
            collection=live_rt_feed, period_start=withdrawn_day
        )
        assert (withdrawn_period.latest_receipt_id, withdrawn_period.coverage_state) == (
            None,
            "unknown",
        )
        assert (
            MeterRequirement.objects.filter(
                period=withdrawn_period, reason="initial", status="pending", background=True
            ).count()
            == 1
        )
        assert MeterRequirement.objects.filter(period__collection=live_rt_feed).count() == 85
        assert not MeterRequirement.objects.filter(
            period__collection=live_rt_feed, retry_until__isnull=False
        ).exists()

        live_st_feed = live_st_sub.collection
        held_month_period = MeterPeriod.objects.get(
            collection=live_st_feed, period_start=held_month[0], period_end=held_month[1]
        )
        assert (held_month_period.latest_receipt_id, held_month_period.coverage_state) == (
            held_month_receipt.pk,
            "complete",
        )
        assert not MeterRequirement.objects.filter(period=held_month_period).exists()
        assert MeterRequirement.objects.filter(period__collection=live_st_feed).count() == 11

        # Legacy jobs & MarketAccount reconciled without touching closed jobs, PKs, or payloads.
        assert (
            list(EpiasCollectionJob.objects.order_by("pk").values_list("pk", flat=True))
            == legacy_job_ids
        )
        for job_id, prior in closed_before.items():
            current = EpiasCollectionJob.objects.values().get(pk=job_id)
            assert current == {
                **prior,
                "subscription_id": None,
                "requirement_id": None,
                "receipt_id": None,
            }
        for job_id in (pending_job.pk, rt_partial_job.pk, running_job.pk):
            row = EpiasCollectionJob.objects.get(pk=job_id)
            assert row.status == "superseded"
            assert (
                row.lease_token,
                row.lease_expires_at,
                row.dispatched_at,
                row.active_meter_request_id,
                row.subscription_id,
                row.requirement_id,
                row.receipt_id,
            ) == (None, None, None, None, None, None, None)
        account = MarketAccount.objects.get(pk=1)
        assert (
            account.kind,
            account.work_id,
            account.lease_token,
            account.lease_expires_at,
            account.reserved_until,
            account.provider_pause_until,
            account.last_call,
            account.last_call_status,
        ) == ("", None, None, None, None, pause_until, "realtime_generation", "429")
        assert list(EpiasSnapshot.objects.order_by("pk").values()) == snapshots_before
        assert list(HostedRun.objects.order_by("pk").values()) == weather_before

        # Delayed legacy message makes zero HTTP calls and leaves MarketAccount untouched.
        http_calls: list[str] = []

        def refuse_http(request: httpx.Request) -> httpx.Response:
            http_calls.append(str(request.url))
            raise AssertionError("Legacy message must not call provider")

        fake_client = EpiasClient(
            httpx.Client(transport=httpx.MockTransport(refuse_http)),
            username=USERNAME,
            password=PASSWORD,
        )
        monkeypatch.setattr(acquisition, "get_epias_client", lambda: fake_client)
        monkeypatch.setattr(market_client, "_cached_client", lambda: fake_client)
        for job_id in (pending_job.pk, running_job.pk, rt_partial_job.pk):
            assert not run_epias_job(job_id, now=cutover_now + timedelta(minutes=1))
        assert http_calls == []

        # Project held receipts: pin receipt, skip equal complete snapshot, project correction.
        projection_now = cutover_now + timedelta(minutes=5)
        queued = project_held(live_rt_sub.pk, projection_now)
        held_jobs = EpiasCollectionJob.objects.filter(
            pk__in=queued, requirement__isnull=True, receipt__isnull=False
        )
        assert set(held_jobs.values_list("target_date", "receipt_id")) == {
            (equal_day, equal_receipt.pk),
            (corrected_day, corrected_receipt.pk),
            (partial_day, partial_day_receipt.pk),
            (held_partial_day, held_partial_receipt.pk),
            (held_empty_day, held_empty_receipt.pk),
            (older_held_day, older_held_receipt.pk),
        }
        assert set(held_jobs.values_list("pk", flat=True)) <= set(
            pending_epias_ids(projection_now, limit=100)
        )
        for job_id in list(held_jobs.order_by("pk").values_list("pk", flat=True)):
            run_epias_job(job_id, now=projection_now)
        assert http_calls == []
        assert list(
            EpiasSnapshot.objects.filter(connection_id=live_link.pk, target_date=equal_day)
            .order_by("pk")
            .values_list("pk", flat=True)
        ) == [equal_snap.pk]
        corrected_snaps = list(
            EpiasSnapshot.objects.filter(
                connection_id=live_link.pk, target_date=corrected_day
            ).order_by("pk")
        )
        assert [s.pk for s in corrected_snaps[:1]] == [corrected_snap.pk]
        assert len(corrected_snaps) == 2
        assert corrected_snaps[1].complete
        assert corrected_snaps[1].available_at >= projection_now
        assert (
            corrected_snaps[1].available_at
            == EpiasCollectionJob.objects.get(pk=corrected_snaps[1].job_id).attempt_ended_at
        )
        assert corrected_snaps[1].readings[0]["total_mwh"] == "2.5"
        partial_snaps = list(
            EpiasSnapshot.objects.filter(
                connection_id=live_link.pk, target_date=partial_day
            ).order_by("pk")
        )
        assert [s.pk for s in partial_snaps[:1]] == [partial_snap.pk]
        assert len(partial_snaps) == 2
        assert partial_snaps[1].complete
        assert partial_snaps[1].available_at >= projection_now
        assert (
            partial_snaps[1].available_at
            == EpiasCollectionJob.objects.get(pk=partial_snaps[1].job_id).attempt_ended_at
        )

        # Reverse of 0025 dedupes colliding post-cutover jobs and never deletes legacy jobs/snaps.
        colliding = EpiasCollectionJob.objects.get(
            subscription=live_rt_sub,
            target_date=cutover_day - 2 * DAY,
        )
        EpiasCollectionJob.objects.filter(pk=colliding.pk).update(
            scheduled_for=pending_job.scheduled_for
        )
        rolled = migrate_schema(*PRE_CUTOVER)
        rolled_job_ids = set(
            historical_rows(rolled, EpiasCollectionJob).values_list("pk", flat=True)
        )
        assert set(legacy_job_ids) <= rolled_job_ids
        assert colliding.pk not in rolled_job_ids
        assert {equal_snap.pk, corrected_snap.pk, partial_snap.pk} <= set(
            historical_rows(rolled, EpiasSnapshot).values_list("pk", flat=True)
        )
    finally:
        forward()


def test_cutover_during_night_window_schedules_yesterday_and_requests_only_non_held_periods(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 03:00 Istanbul (00:00 UTC), inside the 00:00-09:00 Istanbul nightly window.
    night_now = datetime(2026, 12, 10, 0, 0, tzinfo=UTC)
    today = night_now.astimezone(TIMEZONE).date()
    yesterday = today - DAY
    missing_old_day = today - 20 * DAY
    rt_slots = horizon(today, settlement=False)
    st_slots = horizon(today, settlement=True)
    missing_old_month = st_slots[4]

    monkeypatch.setattr(timezone, "now", lambda: night_now)
    try:
        old = migrate_schema(*PRE_CUTOVER)
        system = legacy_system(old)
        _, live_plant, _ = _create_plant(
            old, system, name="Night tracker", approved_at=night_now - 11 * DAY
        )
        _, binned_plant, _ = _create_plant(
            old, system, name="Binned plant", status="suspended", deleted_at=night_now - DAY
        )
        live_link, _ = _create_connection(
            old,
            system,
            live_plant.pk,
            eic=LIVE_EIC,
            realtime_id=810,
            settlement_id=90810,
            connected_at=night_now - 10 * DAY,
            revision=1,
            meter_period_start=1,
        )
        _create_connection(
            old,
            system,
            binned_plant.pk,
            eic=BINNED_EIC,
            realtime_id=811,
            settlement_id=None,
            connected_at=night_now - 10 * DAY,
            enabled=False,
            revision=1,
            meter_period_start=1,
        )
        pub_at = night_now - DAY
        for start_day, end_day in rt_slots:
            if start_day in (yesterday, missing_old_day):
                continue
            _seed_publication(
                old,
                kind=RT,
                eic=LIVE_EIC,
                provider_id=810,
                start_day=start_day,
                end_day=end_day,
                at=pub_at,
            )
        for start_day, end_day in st_slots:
            if (start_day, end_day) == missing_old_month:
                continue
            _seed_publication(
                old,
                kind=ST,
                eic=LIVE_EIC,
                provider_id=90810,
                start_day=start_day,
                end_day=end_day,
                at=pub_at,
            )

        forward()

        rt_feed = MeterCollection.objects.get(source_kind=RT, eic=LIVE_EIC, provider_plant_id=810)
        st_feed = MeterCollection.objects.get(source_kind=ST, eic=LIVE_EIC, provider_plant_id=90810)
        assert not MeterCollection.objects.filter(eic=BINNED_EIC).exists()

        # Cutover creates initial requirements strictly for the non-held horizon periods, with
        # yesterday urgent until 09:00 Istanbul.
        yesterday_req = MeterRequirement.objects.get(
            period__collection=rt_feed, period__period_start=yesterday
        )
        assert (
            yesterday_req.reason,
            yesterday_req.background,
            yesterday_req.status,
            yesterday_req.retry_until,
        ) == ("initial", False, "pending", datetime(2026, 12, 10, 9, 0, tzinfo=TIMEZONE))
        assert set(
            MeterRequirement.objects.filter(period__collection=rt_feed).values_list(
                "period__period_start", "background"
            )
        ) == {(yesterday, False), (missing_old_day, True)}
        assert set(
            MeterRequirement.objects.filter(period__collection=st_feed).values_list(
                "period__period_start", "background"
            )
        ) == {(missing_old_month[0], True)}

        # First dispatcher pass schedules yesterday's real-time requirement first.
        broker = StubBroker()
        actors = register_actors(broker)
        requested_days: list[tuple[str, date, date]] = []

        def respond(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url == AUTH_URL:
                return httpx.Response(201, text=TICKET)
            body = json.loads(request.content)
            start_day = date.fromisoformat(body["startDate"][:10])
            end_day = date.fromisoformat(body["endDate"][:10])
            endpoint = url.rsplit("/", 1)[-1]
            page_req = body.get("page", {"number": 1, "size": 100})
            page_num = int(page_req["number"])
            page_size = int(page_req["size"])
            if page_num == 1:
                requested_days.append((endpoint, start_day, end_day))
            items: list[dict[str, object]] = []
            cur = start_day
            while cur <= end_day:
                day_start = datetime.combine(cur, time.min, TIMEZONE)
                for hour in range(24):
                    items.append(
                        {
                            "date": (day_start + timedelta(hours=hour)).isoformat(),
                            "hour": f"{hour:02}:00",
                            "total": 1.5,
                        }
                    )
                cur += DAY
            offset = (page_num - 1) * page_size
            return httpx.Response(
                200,
                json={
                    "items": items[offset : offset + page_size],
                    "page": {"number": page_num, "size": page_size, "total": len(items)},
                },
            )

        provider = EpiasClient(
            httpx.Client(transport=httpx.MockTransport(respond)),
            username=USERNAME,
            password=PASSWORD,
        )
        monkeypatch.setattr(acquisition, "get_epias_client", lambda: provider)
        monkeypatch.setattr(market_client, "_cached_client", lambda: provider)

        # Drain only the non-held initial requirements first: zero calls for held periods.
        published = dispatch_epias(
            {kind.actor: actors[kind.actor] for kind in MARKET_KINDS},
            now=night_now,
            extra_live_due=lambda *_: False,
        )
        assert published >= 1
        queued_msg = Message.decode(broker.queues[METER_ACQUISITION.queue].get_nowait())
        assert queued_msg.actor_name == METER_ACQUISITION.actor
        assert queued_msg.args == (yesterday_req.pk,)
        broker.queues[METER_ACQUISITION.queue].task_done()
        # Clear unrelated non-meter work created by dispatch_epias so background meter history
        # can drain in this meter-only test.
        ScheduleDiscoveryJob.objects.all().delete()
        DirectoryRefresh.objects.all().delete()

        # Execute every open requirement created for tonight's run (rolling + non-held initial).
        # Older held periods (outside rolling) are never requested from the provider.
        rolling_rt = {d for d, _ in rt_slots[:7]}
        rolling_st = {s for s, _ in st_slots[:2]}
        for req_id in list(
            MeterRequirement.objects.filter(status="pending")
            .order_by("background", "pk")
            .values_list("pk", flat=True)
        ):
            acquisition.acquire_meter_period(
                req_id, now=night_now, admit=lambda *_: True, extra_live_due=lambda *_: False
            )
        project_at = night_now + timedelta(seconds=5)
        monkeypatch.setattr(timezone, "now", lambda: project_at)
        for job_id in pending_epias_ids(project_at, limit=200):
            actors[METERING.actor](job_id)

        rt_called = {start for ep, start, _ in requested_days if ep == "realtime-generation"}
        st_called = {start for ep, start, _ in requested_days if ep == "injection-quantity"}
        assert yesterday in rt_called
        assert missing_old_day in rt_called
        assert rt_called == rolling_rt | {missing_old_day}
        assert st_called == rolling_st | {missing_old_month[0]}
        assert len(requested_days) == len(rt_called) + len(st_called)
        assert EpiasSnapshot.objects.filter(
            connection_id=live_link.pk, target_date=yesterday, complete=True
        ).exists()
    finally:
        forward()


def test_cutover_reconciles_committed_legacy_receipts_agrees_with_hydration_and_avoids_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.test.utils import CaptureQueriesContext

    from pyracast.metering.requirements import seed_collection
    from pyracast.metering.subscriptions import reconcile_projections

    cutover_now = datetime(2026, 12, 10, 11, 0, tzinfo=UTC)
    cutover_day = cutover_now.astimezone(TIMEZONE).date()
    aba_day = cutover_day - 5 * DAY
    attested_day = cutover_day - 6 * DAY
    in_horizon_committed_day = cutover_day - 7 * DAY
    out_horizon_committed_day = cutover_day - 105 * DAY
    withdrawn_outside_day = cutover_day - 102 * DAY
    interval_withdrawn_day = cutover_day - 8 * DAY
    prefix_withdrawn_day = cutover_day - 9 * DAY
    rt_identity = {"id": 820, "eic": LIVE_EIC, "name": "Plant 820", "short_name": ""}

    monkeypatch.setattr(timezone, "now", lambda: cutover_now)
    try:
        old = migrate_schema(*PRE_CUTOVER)
        system = legacy_system(old)
        _, plant, config = _create_plant(
            old,
            system,
            name="Committed cutover plant",
            approved_at=cutover_now - 120 * DAY,
            production_start=date(2026, 1, 1),
        )
        link, _ = _create_connection(
            old,
            system,
            plant.pk,
            eic=LIVE_EIC,
            realtime_id=820,
            settlement_id=None,
            connected_at=cutover_now - 110 * DAY,
            revision=1,
            meter_period_start=1,
        )
        # Earliest legacy job freezes the entry floor deep enough to include the 105-day slot.
        historical_create(
            old,
            EpiasCollectionJob,
            connection_id=link.pk,
            plant_id=plant.pk,
            configuration_id=config.pk,
            connection_revision=1,
            source_kind=RT,
            provider_plant=rt_identity,
            target_date=out_horizon_committed_day,
            scheduled_for=cutover_now - 105 * DAY,
            available_at=cutover_now - 105 * DAY,
            status="succeeded",
            attempts=1,
        )

        # Case 1: A -> B -> A without supplied revisions (reused edition A must win).
        ed_a, _, _ = _seed_publication(
            old,
            kind=RT,
            eic=LIVE_EIC,
            provider_id=820,
            start_day=aba_day,
            end_day=aba_day,
            at=cutover_now - 4 * DAY,
            value="1.5",
        )
        _seed_publication(
            old,
            kind=RT,
            eic=LIVE_EIC,
            provider_id=820,
            start_day=aba_day,
            end_day=aba_day,
            at=cutover_now - 3 * DAY,
            value="2.5",
        )
        _, final_a_receipt, _ = _seed_publication(
            old,
            kind=RT,
            eic=LIVE_EIC,
            provider_id=820,
            start_day=aba_day,
            end_day=aba_day,
            at=cutover_now - 2 * DAY,
            value="1.5",
            existing_edition=ed_a,
        )

        # Case 2: edition's first receipt lacked EIC attestation, later receipt matched.
        ed_unatt, _, _ = _seed_publication(
            old,
            kind=RT,
            eic="",
            provider_id=820,
            start_day=attested_day,
            end_day=attested_day,
            at=cutover_now - 3 * DAY,
            value="3.0",
        )
        _, attested_receipt, _ = _seed_publication(
            old,
            kind=RT,
            eic=LIVE_EIC,
            provider_id=820,
            start_day=attested_day,
            end_day=attested_day,
            at=cutover_now - 2 * DAY,
            value="3.0",
            existing_edition=ed_unatt,
        )

        # Case 3: committed legacy receipts whose publication step crashed before cutover
        # (both inside and outside the 90-day horizon).
        _, in_horizon_receipt, _ = _seed_publication(
            old,
            kind=RT,
            eic=LIVE_EIC,
            provider_id=820,
            start_day=in_horizon_committed_day,
            end_day=in_horizon_committed_day,
            at=cutover_now - timedelta(minutes=10),
            value="4.5",
            publish=False,
        )
        _, out_horizon_receipt, _ = _seed_publication(
            old,
            kind=RT,
            eic=LIVE_EIC,
            provider_id=820,
            start_day=out_horizon_committed_day,
            end_day=out_horizon_committed_day,
            at=cutover_now - timedelta(minutes=9),
            value="5.5",
            publish=False,
        )
        for day, receipt in (
            (in_horizon_committed_day, in_horizon_receipt),
            (out_horizon_committed_day, out_horizon_receipt),
        ):
            historical_create(
                old,
                EpiasCollectionJob,
                connection_id=link.pk,
                plant_id=plant.pk,
                configuration_id=config.pk,
                connection_revision=1,
                source_kind=RT,
                provider_plant=rt_identity,
                target_date=day,
                scheduled_for=cutover_now - timedelta(minutes=15),
                available_at=cutover_now - timedelta(minutes=15),
                status="running",
                attempts=1,
                lease_token=uuid4(),
                lease_expires_at=cutover_now + timedelta(minutes=5),
                active_meter_request_id=receipt.request_id,
            )

        # Case 4: eligible A followed by fully withdrawn B outside horizon -> A must win;
        # interval-withdrawn B keeps B's unaffected hours.
        _, outside_a_receipt, _ = _seed_publication(
            old,
            kind=RT,
            eic=LIVE_EIC,
            provider_id=820,
            start_day=withdrawn_outside_day,
            end_day=withdrawn_outside_day,
            at=cutover_now - 4 * DAY,
            value="6.25",
        )
        outside_b_ed, _, _ = _seed_publication(
            old,
            kind=RT,
            eic=LIVE_EIC,
            provider_id=820,
            start_day=withdrawn_outside_day,
            end_day=withdrawn_outside_day,
            at=cutover_now - 3 * DAY,
            value="7.25",
        )
        historical_create(
            old,
            MeterWithdrawal,
            edition_id=outside_b_ed.pk,
            starts_at=outside_b_ed.period_start,
            ends_at=outside_b_ed.period_start + timedelta(hours=12),
            notice_reference="cutover-full-withdrawal-part-1",
            notice_sha256="c" * 64,
            reason="Full recall first half",
            effective_at=cutover_now - DAY,
            recorded_by_id=system.admin.pk,
        )
        historical_create(
            old,
            MeterWithdrawal,
            edition_id=outside_b_ed.pk,
            starts_at=outside_b_ed.period_start + timedelta(hours=12),
            ends_at=outside_b_ed.period_end,
            notice_reference="cutover-full-withdrawal-part-2",
            notice_sha256="e" * 64,
            reason="Full recall second half",
            effective_at=cutover_now - DAY,
            recorded_by_id=system.admin.pk,
        )
        _seed_publication(
            old,
            kind=RT,
            eic=LIVE_EIC,
            provider_id=820,
            start_day=interval_withdrawn_day,
            end_day=interval_withdrawn_day,
            at=cutover_now - 4 * DAY,
            value="8.0",
        )
        interval_b_ed, interval_b_receipt, _ = _seed_publication(
            old,
            kind=RT,
            eic=LIVE_EIC,
            provider_id=820,
            start_day=interval_withdrawn_day,
            end_day=interval_withdrawn_day,
            at=cutover_now - 3 * DAY,
            value="8.5",
        )
        historical_create(
            old,
            MeterWithdrawal,
            edition_id=interval_b_ed.pk,
            starts_at=interval_b_ed.period_start,
            ends_at=interval_b_ed.period_start + timedelta(hours=6),
            notice_reference="cutover-interval-withdrawal",
            notice_sha256="d" * 64,
            reason="Partial morning recall",
            effective_at=cutover_now - DAY,
            recorded_by_id=system.admin.pk,
        )
        historical_create(
            old,
            MeterWithdrawal,
            edition_id=interval_b_ed.pk,
            starts_at=interval_b_ed.period_start + timedelta(hours=2),
            ends_at=interval_b_ed.period_start + timedelta(hours=4),
            notice_reference="cutover-interval-overlap",
            notice_sha256="f" * 64,
            reason="Overlapping subset recall",
            effective_at=cutover_now - DAY,
            recorded_by_id=system.admin.pk,
        )
        historical_create(
            old,
            MeterWithdrawal,
            edition_id=interval_b_ed.pk,
            starts_at=interval_b_ed.period_start + timedelta(hours=10),
            ends_at=interval_b_ed.period_start + timedelta(hours=11),
            notice_reference="cutover-interval-gap",
            notice_sha256="1" * 64,
            reason="Disjoint afternoon recall",
            effective_at=cutover_now - DAY,
            recorded_by_id=system.admin.pk,
        )
        prefix_ed, prefix_receipt, _ = _seed_publication(
            old,
            kind=RT,
            eic=LIVE_EIC,
            provider_id=820,
            start_day=prefix_withdrawn_day,
            end_day=prefix_withdrawn_day,
            at=cutover_now - 3 * DAY,
            value="9.0",
        )
        historical_create(
            old,
            MeterWithdrawal,
            edition_id=prefix_ed.pk,
            starts_at=prefix_ed.period_start,
            ends_at=prefix_ed.period_start + timedelta(hours=6),
            notice_reference="cutover-prefix-partial-withdrawal",
            notice_sha256="2" * 64,
            reason="Prefix-only recall",
            effective_at=cutover_now - DAY,
            recorded_by_id=system.admin.pk,
        )

        with CaptureQueriesContext(connection) as queries:
            forward()

        # Item 10: cutover data step never selects JSON blob columns from editions or receipts.
        json_columns = (
            '"readings"',
            '"raw_items"',
            '"day_completeness"',
            '"pages"',
            '"candidate_readings"',
            '"candidate_raw_items"',
        )
        for entry in queries.captured_queries:
            sql_text = entry["sql"]
            if sql_text.startswith("SELECT ") and (
                '"metering_meteredition"' in sql_text or '"metering_meterreceipt"' in sql_text
            ):
                assert not any(col in sql_text for col in json_columns), sql_text

        feed = MeterCollection.objects.get(source_kind=RT, eic=LIVE_EIC, provider_plant_id=820)
        assert MeterPeriod.objects.get(collection=feed, period_start=aba_day).latest_receipt_id == (
            final_a_receipt.pk
        )
        assert (
            MeterPeriod.objects.get(collection=feed, period_start=attested_day).latest_receipt_id
            == attested_receipt.pk
        )
        assert (
            MeterPeriod.objects.get(
                collection=feed, period_start=withdrawn_outside_day
            ).latest_receipt_id
            == outside_a_receipt.pk
        )
        assert (
            MeterPeriod.objects.get(
                collection=feed, period_start=interval_withdrawn_day
            ).latest_receipt_id
            == interval_b_receipt.pk
        )
        assert (
            MeterPeriod.objects.get(
                collection=feed, period_start=prefix_withdrawn_day
            ).latest_receipt_id
            == prefix_receipt.pk
        )

        # Committed legacy receipts were published, hydrated as held, and never queued for fetch.
        for day, receipt in (
            (in_horizon_committed_day, in_horizon_receipt),
            (out_horizon_committed_day, out_horizon_receipt),
        ):
            assert MeterPublication.objects.filter(edition_id=receipt.edition_id).exists()
            period = MeterPeriod.objects.get(collection=feed, period_start=day)
            assert (period.latest_receipt_id, period.coverage_state) == (receipt.pk, "complete")
            assert not MeterRequirement.objects.filter(period=period).exists()

        # Post-cutover projection delivers committed legacy receipts, including outside horizon.
        project_at = cutover_now + timedelta(minutes=1)
        reconcile_projections(feed.pk, project_at)
        for job_id in pending_epias_ids(project_at, limit=100):
            run_epias_job(job_id, now=project_at)
        for day, expected_value in (
            (aba_day, "1.5"),
            (attested_day, "3"),
            (in_horizon_committed_day, "4.5"),
            (out_horizon_committed_day, "5.5"),
            (withdrawn_outside_day, "6.25"),
        ):
            snap = EpiasSnapshot.objects.get(connection_id=link.pk, target_date=day)
            assert snap.complete
            assert snap.readings[0]["total_mwh"] == expected_value

        # Pin that migration seeding and requirements._hydrate_held_publications agree identically.
        expected_held = dict(
            MeterPeriod.objects.filter(
                collection=feed, latest_receipt_id__isnull=False
            ).values_list("period_start", "latest_receipt_id")
        )
        mirror = MeterCollection.objects.create(
            source_kind=RT,
            eic=LIVE_EIC,
            provider_plant_id=820,
            public_scope_key="agreement-check",
            opened_at=cutover_now,
        )
        seed_collection(mirror, cutover_now)
        hydrated = dict(
            MeterPeriod.objects.filter(
                collection=mirror, latest_receipt_id__isnull=False
            ).values_list("period_start", "latest_receipt_id")
        )
        assert hydrated == expected_held
    finally:
        forward()
