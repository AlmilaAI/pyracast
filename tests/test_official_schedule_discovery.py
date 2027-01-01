import json
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, cast
from unittest.mock import patch

import httpx
import pytest
from django.db import IntegrityError
from django.utils import timezone

from pyracast.epias import AUTH_URL, BASE_URL, PMS_URL, EpiasClient, EpiasError
from pyracast.errors import ForbiddenError
from pyracast.metering import official_schedules
from pyracast.metering.models import (
    EpiasConnection,
    EpiasConnectionRevision,
    OfficialScheduleBasis,
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
    OfficialScheduleSource,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedule_discovery import (
    enqueue_discovery,
    run_official_schedule_discovery,
)
from pyracast.metering.official_schedule_scheduler import enqueue_official_schedule_jobs
from pyracast.metering.official_schedules import (
    OfficialScheduleUnitInput,
    collect_official_schedule,
    configure_official_schedule,
    confirm_official_schedule_basis,
    discover_official_schedule_mapping,
    official_schedule_hours,
    revoke_official_schedule,
)
from pyracast.plants.models import MeasurementBasis, Plant, PlantConfiguration
from tests.support.domain import NOW, System
from tests.support.epias import PASSWORD, TICKET, USERNAME
from tests.support.meter_periods import seed_activation, seed_revision
from tests.support.official_schedule import permit_without_job_lease
from tests.support.past_start import moved_to
from tests.support.plant_operations import make_plant
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)
PLANT_EIC = "40W000000000788Y"
UNIT_EIC = "40W000000000841Z"
OTHER_EIC = "40W000000000842Z"
OWN_NEED_UNIT: dict[str, object] = {
    "id": 842,
    "eic": OTHER_EIC,
    "name": "EXACT UNIT_İÇ İHTİYAÇ DİĞER",
}
TODAY = NOW.date()
YESTERDAY = TODAY - timedelta(days=1)
LATE = datetime(2027, 12, 8, 10, tzinfo=UTC)


class CatalogServer:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.plant_matches = 1
        self.pms_units: list[dict[str, object]] = [
            {"id": 841, "eic": UNIT_EIC, "name": "Exact unit"}
        ]
        self.organizations = list(range(1, 1002))
        self.bulk_rows: list[dict[str, object]] = [
            {"orgId": 502, "id": 841, "eic": UNIT_EIC, "name": "Verified unit"}
        ]
        self.known_units: list[dict[str, object]] = [
            {"id": 841, "eic": UNIT_EIC, "name": "Verified unit"}
        ]
        self.before_market_directory: Callable[[], None] = lambda: None

    def respond(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        assert request.headers["TGT"] == TICKET
        assert request.method == "POST"
        body = json.loads(request.content)
        self.calls.append((url, body))
        day = date.fromisoformat(body["startDate"][:10])
        assert body["startDate"] == f"{day.isoformat()}T00:00:00+03:00"
        if "endDate" in body:
            assert body["endDate"] == f"{day.isoformat()}T23:00:00+03:00"
        pms_id = 71 if day == TODAY else 92
        if url == f"{PMS_URL}/power-plant-list-by-organization-id":
            assert set(body) == {"startDate", "endDate"}
            items = [
                {"id": pms_id + n, "eic": PLANT_EIC, "name": "Identical display name"}
                for n in range(self.plant_matches)
            ] + [{"id": 12345, "eic": OTHER_EIC, "name": "Identical display name"}]
        elif url == f"{PMS_URL}/uevcb-list-by-power-plant-id":
            assert body["powerPlantId"] == pms_id
            items = self.pms_units
        elif url == f"{BASE_URL}/organization-list":
            self.before_market_directory()
            items = [{"organizationId": identifier} for identifier in self.organizations]
        elif url == f"{BASE_URL}/uevcb-list-bulk":
            assert 1 <= len(body["organizationIds"]) <= 500
            items = [row for row in self.bulk_rows if row["orgId"] in body["organizationIds"]]
        elif url == f"{BASE_URL}/uevcb-list":
            assert body["organizationId"] == 502
            items = self.known_units
        else:
            assert url == f"{BASE_URL}/dpp-first-version"
            assert (body["organizationId"], body["uevcbId"], body["region"]) == (
                502,
                self.pms_units[0]["id"],
                "TR1",
            )
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "date": f"{day.isoformat()}T{hour:02d}:00:00+03:00",
                            "time": f"{hour:02d}:00",
                            "gunes": 0 if hour < 9 else 2.375,
                            "toplam": 0 if hour < 9 else 2.375,
                        }
                        for hour in range(24)
                    ],
                    "page": {"total": 24, "number": 1, "size": 100},
                },
            )
        return httpx.Response(200, json={"items": items})


@pytest.fixture
def trusted(monkeypatch: pytest.MonkeyPatch) -> tuple[System, Plant, EpiasConnectionRevision]:
    system, plant = make_plant(monkeypatch)
    connected = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=788,
        eic=PLANT_EIC,
        name="Metered plant",
        connected_by=system.admin,
    )
    revision = seed_activation(connected, NOW - timedelta(days=30))
    return system, plant, revision


def test_discovery_archives_dated_plant_evidence_and_audits_basis_separately(
    trusted: tuple[System, Plant, EpiasConnectionRevision], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, revision = trusted
    server = CatalogServer()
    with httpx.Client(transport=httpx.MockTransport(server.respond)) as http:
        provider = EpiasClient(http, username=USERNAME, password=PASSWORD)
        mapping = discover_official_schedule_mapping(
            revision.connection_id,
            revision.revision,
            now=NOW,
            client=provider,
        )
        assert mapping is not None
        assert mapping.source == OfficialScheduleSource.EPIAS_PMS
        assert (mapping.connection_revision_id, mapping.plant_id) == (revision.pk, plant.pk)
        assert (mapping.plant_eic, mapping.pms_plant_id) == (PLANT_EIC, 71)
        assert mapping.starts_on == TODAY - timedelta(days=364)
        assert mapping.configured_by_id is None
        assert mapping.measurement_basis is None
        assert mapping.units.values_list(
            "organization_id", "uevcb_id", "uevcb_eic", "name"
        ).get() == (502, 841, UNIT_EIC, "Verified unit")
        assert [
            len(cast(list[int], body["organizationIds"]))
            for url, body in server.calls
            if url.endswith("/uevcb-list-bulk")
        ] == [500, 500, 1]
        server.calls.clear()
        repeated = discover_official_schedule_mapping(
            revision.connection_id, revision.revision, now=NOW, client=provider
        )
        assert repeated == mapping
        assert server.calls == []
        server.pms_units[0]["id"] = 941
        server.bulk_rows[0]["id"] = 941
        receipt = collect_official_schedule(mapping.pk, YESTERDAY, client=provider)
        assert receipt is not None
        snapshot = receipt.snapshot
        assert snapshot is not None
        assert snapshot.unit_series[0]["pms_plant_id"] == 92
        assert snapshot.unit_series[0]["uevcb_id"] == 941
        assert [url.rsplit("/", 1)[-1] for url, _ in server.calls] == [
            "power-plant-list-by-organization-id",
            "uevcb-list-by-power-plant-id",
            "organization-list",
            "uevcb-list-bulk",
            "uevcb-list-bulk",
            "uevcb-list-bulk",
            "dpp-first-version",
        ]
        server.calls.clear()
        server.pms_units.append({"id": 842, "eic": OTHER_EIC})
        with pytest.raises(EpiasError, match="epias_schedule_identity_mismatch"):
            collect_official_schedule(mapping.pk, YESTERDAY, client=provider, refresh=True)
        assert [url.rsplit("/", 1)[-1] for url, _ in server.calls] == [
            "power-plant-list-by-organization-id",
            "uevcb-list-by-power-plant-id",
        ]
    begin = datetime(2026, 11, 7, 21, tzinfo=UTC)
    finish = begin + timedelta(days=1)
    rows = official_schedule_hours(plant, begin, finish)
    assert len(rows) == 24
    assert rows[0].planned_mwh == Decimal(0)
    assert rows[9].planned_mwh == Decimal("2.375")
    assert {row.measurement_basis for row in rows} == {None}
    with pytest.raises(ForbiddenError):
        confirm_official_schedule_basis(
            mapping.pk,
            actor=system.member,
            starts_on=YESTERDAY,
            measurement_basis=MeasurementBasis.NET_EXPORT,
        )
    monkeypatch.setattr(timezone, "now", lambda: snapshot.retrieved_at + timedelta(seconds=1))
    confirmation = confirm_official_schedule_basis(
        mapping.pk,
        actor=system.admin,
        starts_on=YESTERDAY,
        measurement_basis=MeasurementBasis.NET_EXPORT,
    )
    assert (
        confirm_official_schedule_basis(
            mapping.pk,
            actor=system.admin,
            starts_on=YESTERDAY,
            measurement_basis=MeasurementBasis.NET_EXPORT,
        )
        == confirmation
    )
    assert confirmation.confirmed_by_id == system.admin.pk
    assert official_schedule_hours(plant, begin, finish, known_by=snapshot.retrieved_at) == rows
    updated = official_schedule_hours(plant, begin, finish)
    assert {row.measurement_basis for row in updated} == {MeasurementBasis.NET_EXPORT}
    assert {row.snapshot_id for row in updated} == {snapshot.pk}
    with pytest.raises(IntegrityError, match="confirmations are immutable"):
        OfficialScheduleBasis.objects.filter(pk=confirmation.pk).update(
            measurement_basis=MeasurementBasis.AC_GENERATION
        )


@pytest.mark.parametrize(
    ("issue", "code"),
    [
        ("missing_plant", "schedule_discovery_unmatched"),
        ("duplicate_plant", "schedule_discovery_ambiguous"),
        ("missing_pms_unit", "request_failed"),
        ("missing_eic", "schedule_discovery_ambiguous"),
        ("partial_orgs", "schedule_discovery_unmatched"),
        ("unlisted_second_unit", "schedule_discovery_unmatched"),
        ("only_own_need_unit", "schedule_discovery_unmatched"),
        ("duplicate_org_match", "schedule_discovery_ambiguous"),
        ("duplicate_organization", "schedule_discovery_ambiguous"),
    ],
)
def test_missing_or_conflicting_identity_never_creates_a_mapping(
    trusted: tuple[System, Plant, EpiasConnectionRevision], issue: str, code: str
) -> None:
    _, _, revision = trusted
    server = CatalogServer()
    if issue == "missing_plant":
        server.plant_matches = 0
    elif issue == "duplicate_plant":
        server.plant_matches = 2
    elif issue == "missing_pms_unit":
        server.pms_units = []
    elif issue == "missing_eic":
        server.pms_units = [{"id": 841, "eic": None}]
    elif issue == "partial_orgs":
        server.bulk_rows.clear()
    elif issue == "unlisted_second_unit":
        server.pms_units.append({"id": 842, "eic": OTHER_EIC, "name": "Second unit"})
    elif issue == "only_own_need_unit":
        server.pms_units = [OWN_NEED_UNIT]
    elif issue == "duplicate_org_match":
        server.bulk_rows.append({"orgId": 3, "id": 841, "eic": UNIT_EIC})
    else:
        server.organizations.append(501)
    with httpx.Client(transport=httpx.MockTransport(server.respond)) as http:
        provider = EpiasClient(http, username=USERNAME, password=PASSWORD)
        with pytest.raises(EpiasError, match=f"epias_{code}") as error:
            discover_official_schedule_mapping(
                revision.connection_id, revision.revision, now=NOW, client=provider
            )
    assert error.value.retryable is (issue == "missing_pms_unit")
    assert OfficialScheduleMapping.objects.count() == 0
    assert OfficialScheduleSnapshot.objects.count() == 0


def test_a_unit_for_own_need_that_files_no_plan_leaves_the_plan_link_whole(
    trusted: tuple[System, Plant, EpiasConnectionRevision],
) -> None:
    _, _, revision = trusted
    server = CatalogServer()
    server.pms_units.append(OWN_NEED_UNIT)
    with httpx.Client(transport=httpx.MockTransport(server.respond)) as http:
        provider = EpiasClient(http, username=USERNAME, password=PASSWORD)
        mapping = discover_official_schedule_mapping(
            revision.connection_id, revision.revision, now=NOW, client=provider
        )
        assert mapping is not None
        assert list(mapping.units.values_list("uevcb_id", "uevcb_eic")) == [(841, UNIT_EIC)]
        receipt = collect_official_schedule(mapping.pk, YESTERDAY, client=provider)
        assert receipt is not None
        assert receipt.snapshot is not None
        # Once the unit files a plan too, the first unit alone is no longer the plant's plan.
        server.bulk_rows.append({"orgId": 502, **OWN_NEED_UNIT})
        with pytest.raises(EpiasError, match="epias_schedule_identity_mismatch"):
            collect_official_schedule(mapping.pk, YESTERDAY, client=provider, refresh=True)


def test_a_unit_for_own_need_that_files_a_plan_belongs_to_the_plan_link(
    trusted: tuple[System, Plant, EpiasConnectionRevision],
) -> None:
    _, _, revision = trusted
    server = CatalogServer()
    server.pms_units.append(OWN_NEED_UNIT)
    server.bulk_rows.append({"orgId": 502, **OWN_NEED_UNIT})
    with httpx.Client(transport=httpx.MockTransport(server.respond)) as http:
        mapping = discover_official_schedule_mapping(
            revision.connection_id,
            revision.revision,
            now=NOW,
            client=EpiasClient(http, username=USERNAME, password=PASSWORD),
        )
    assert mapping is not None
    assert set(mapping.units.values_list("uevcb_id", flat=True)) == {841, 842}


def test_saved_manual_scope_and_disabled_or_revoked_sources_skip_discovery(
    trusted: tuple[System, Plant, EpiasConnectionRevision],
) -> None:
    system, plant, revision = trusted
    server = CatalogServer()
    with httpx.Client(transport=httpx.MockTransport(server.respond)) as http:
        provider = EpiasClient(http, username=USERNAME, password=PASSWORD)
        manual = configure_official_schedule(
            plant.pk,
            actor=system.admin,
            starts_on=TODAY - timedelta(days=5),
            ends_before=TODAY + timedelta(days=1),
            units=(OfficialScheduleUnitInput(502, 841, UNIT_EIC),),
            client=provider,
        )
        server.calls.clear()
        assert (
            discover_official_schedule_mapping(
                revision.connection_id, revision.revision, now=NOW, client=provider
            )
            is None
        )
        assert server.calls == []
        assert revoke_official_schedule(manual.pk, actor=system.admin)
        with permit_without_job_lease(system.admin, NOW) as publication:
            assert (
                discover_official_schedule_mapping(
                    revision.connection_id,
                    revision.revision,
                    now=NOW,
                    client=provider,
                    publication=publication,
                )
                is None
            )
        discovered = discover_official_schedule_mapping(
            revision.connection_id, revision.revision, now=NOW, client=provider
        )
        assert discovered is not None
        EpiasConnection.objects.filter(pk=revision.connection_id).update(enabled=False)
        server.calls.clear()
        assert (
            discover_official_schedule_mapping(
                revision.connection_id, revision.revision, now=NOW, client=provider
            )
            is None
        )
        with pytest.raises(EpiasError, match="epias_schedule_mapping_unavailable"):
            collect_official_schedule(discovered.pk, YESTERDAY, client=provider)
        assert server.calls == []
        EpiasConnection.objects.filter(pk=revision.connection_id).update(enabled=True)
        assert revoke_official_schedule(discovered.pk, actor=system.admin)
        assert (
            discover_official_schedule_mapping(
                revision.connection_id, revision.revision, now=NOW, client=provider
            )
            is None
        )
        assert server.calls == []


def test_a_plan_found_late_follows_a_first_past_day_that_moves_earlier(
    trusted: tuple[System, Plant, EpiasConnectionRevision],
) -> None:
    _, _, revision = trusted
    october, may = date(2026, 10, 1), date(2026, 5, 1)
    moved_to(october)
    with httpx.Client(transport=httpx.MockTransport(CatalogServer().respond)) as http:
        provider = EpiasClient(http, username=USERNAME, password=PASSWORD)
        mapping = discover_official_schedule_mapping(
            revision.connection_id, revision.revision, now=LATE, client=provider
        )
    assert mapping is not None
    jobs = mapping.collection_jobs.order_by("target_date")
    enqueue_official_schedule_jobs(LATE)
    assert jobs.values_list("target_date", flat=True)[0] == october
    moved_to(may)
    enqueue_official_schedule_jobs(LATE)
    assert jobs.values_list("target_date", flat=True)[0] == may


def test_a_plan_found_late_begins_when_its_units_left_another_plant(
    trusted: tuple[System, Plant, EpiasConnectionRevision],
) -> None:
    system, _, revision = trusted
    left_on = date(2026, 6, 1)
    with httpx.Client(transport=httpx.MockTransport(CatalogServer().respond)) as http:
        provider = EpiasClient(http, username=USERNAME, password=PASSWORD)
        configure_official_schedule(
            sibling_plant(system).pk,
            actor=system.admin,
            starts_on=date(2026, 2, 1),
            ends_before=left_on,
            units=(OfficialScheduleUnitInput(502, 841, UNIT_EIC),),
            client=provider,
        )
        mapping = discover_official_schedule_mapping(
            revision.connection_id, revision.revision, now=LATE, client=provider
        )
    assert mapping is not None
    assert mapping.starts_on == left_on


def test_a_plan_found_late_leaves_the_days_before_its_plant_produced(
    trusted: tuple[System, Plant, EpiasConnectionRevision],
) -> None:
    system, plant, revision = trusted
    june = date(2026, 6, 1)
    PlantConfiguration.objects.filter(plant=plant).update(production_start=june)
    with httpx.Client(transport=httpx.MockTransport(CatalogServer().respond)) as http:
        provider = EpiasClient(http, username=USERNAME, password=PASSWORD)
        mapping = discover_official_schedule_mapping(
            revision.connection_id, revision.revision, now=LATE, client=provider
        )
        assert mapping is not None
        assert mapping.starts_on == june
        # No day is asked for on which the unit could not be the plant's.
        enqueue_official_schedule_jobs(LATE)
        jobs = mapping.collection_jobs.order_by("target_date")
        assert jobs.values_list("target_date", flat=True)[0] == june
        # They are free for the plant that held the unit then.
        earlier = configure_official_schedule(
            sibling_plant(system).pk,
            actor=system.admin,
            starts_on=date(2026, 2, 1),
            ends_before=june,
            units=(OfficialScheduleUnitInput(502, 841, UNIT_EIC),),
            client=provider,
        )
    assert (earlier.starts_on, earlier.ends_before) == (date(2026, 2, 1), june)


def test_a_found_plan_ends_where_another_plant_takes_over_its_units(
    trusted: tuple[System, Plant, EpiasConnectionRevision],
) -> None:
    system, _, revision = trusted
    takes_over = LATE.date() + timedelta(days=30)
    with httpx.Client(transport=httpx.MockTransport(CatalogServer().respond)) as http:
        provider = EpiasClient(http, username=USERNAME, password=PASSWORD)
        configure_official_schedule(
            sibling_plant(system).pk,
            actor=system.admin,
            starts_on=takes_over,
            ends_before=None,
            units=(OfficialScheduleUnitInput(502, 841, UNIT_EIC),),
            client=provider,
        )
        mapping = discover_official_schedule_mapping(
            revision.connection_id, revision.revision, now=LATE, client=provider
        )
    assert mapping is not None
    assert mapping.ends_before == takes_over


def test_discovery_keeps_automatic_scope_between_and_beyond_manual_periods(
    trusted: tuple[System, Plant, EpiasConnectionRevision],
) -> None:
    system, plant, revision = trusted
    server = CatalogServer()
    with httpx.Client(transport=httpx.MockTransport(server.respond)) as http:
        provider = EpiasClient(http, username=USERNAME, password=PASSWORD)
        for starts, ends in (
            (TODAY - timedelta(days=120), TODAY - timedelta(days=14)),
            (TODAY + timedelta(days=7), None),
        ):
            configure_official_schedule(
                plant.pk,
                actor=system.admin,
                starts_on=starts,
                ends_before=ends,
                units=(OfficialScheduleUnitInput(502, 841, UNIT_EIC),),
                client=provider,
            )
        discovered = discover_official_schedule_mapping(
            revision.connection_id, revision.revision, now=NOW, client=provider
        )
    assert discovered is not None
    assert discovered.starts_on == TODAY - timedelta(days=364)
    assert discovered.ends_before is None
    sibling = sibling_plant(system)
    with pytest.raises(IntegrityError, match="connection belongs to another identity"):
        OfficialScheduleMapping.objects.create(
            plant=sibling,
            starts_on=TODAY,
            source=OfficialScheduleSource.EPIAS_PMS,
            plant_eic=PLANT_EIC,
            pms_plant_id=71,
            connection_revision=revision,
            verified_revision=revision,
        )


def test_discovery_rechecks_manual_priority_at_publication(
    trusted: tuple[System, Plant, EpiasConnectionRevision],
) -> None:
    system, plant, revision = trusted
    server = CatalogServer()
    with httpx.Client(transport=httpx.MockTransport(server.respond)) as http:
        provider = EpiasClient(http, username=USERNAME, password=PASSWORD)

        def save_manual_during_discovery() -> None:
            configure_official_schedule(
                plant.pk,
                actor=system.admin,
                starts_on=TODAY,
                ends_before=None,
                units=(OfficialScheduleUnitInput(502, 841, UNIT_EIC),),
                client=provider,
            )

        publish = official_schedules._publish_discovery

        def before_publish(*args: Any) -> OfficialScheduleMapping | None:
            with patch.object(official_schedules, "_publish_discovery", publish):
                save_manual_during_discovery()
            return publish(*args)

        with patch.object(official_schedules, "_publish_discovery", before_publish):
            assert (
                discover_official_schedule_mapping(
                    revision.connection_id, revision.revision, now=NOW, client=provider
                )
                is None
            )
        mapping = OfficialScheduleMapping.objects.get()
        assert mapping.source == OfficialScheduleSource.MANUAL
        with pytest.raises(EpiasError, match="invalid_epias_schedule_period"):
            confirm_official_schedule_basis(
                mapping.pk,
                actor=system.admin,
                starts_on=TODAY,
                measurement_basis=MeasurementBasis.NET_EXPORT,
            )
        with pytest.raises(EpiasError, match="invalid_epias_schedule_period"):
            confirm_official_schedule_basis(
                mapping.pk + 1,
                actor=system.admin,
                starts_on=TODAY,
                measurement_basis=MeasurementBasis.NET_EXPORT,
            )


@pytest.mark.parametrize("unit_changed", [False, True], ids=["same_units", "changed_unit"])
@pytest.mark.parametrize("same_day", [False, True])
def test_a_new_verified_meter_revision_keeps_or_ends_the_automatic_scope_by_plan_identity(
    trusted: tuple[System, Plant, EpiasConnectionRevision],
    same_day: bool,
    unit_changed: bool,
) -> None:
    _, plant, revision = trusted
    if same_day:
        OfficialScheduleMapping.objects.create(
            plant=plant,
            starts_on=YESTERDAY,
            ends_before=TODAY,
            source=OfficialScheduleSource.EPIAS_PMS,
            connection_revision=revision,
            verified_revision=revision,
            plant_eic=PLANT_EIC,
            pms_plant_id=71,
        )
    server = CatalogServer()
    with httpx.Client(transport=httpx.MockTransport(server.respond)) as http:
        provider = EpiasClient(http, username=USERNAME, password=PASSWORD)
        initial = discover_official_schedule_mapping(
            revision.connection_id, revision.revision, now=NOW, client=provider
        )
        assert initial is not None
        if same_day:
            assert initial.starts_on == TODAY
        EpiasConnection.objects.filter(pk=revision.connection_id).update(
            revision=2, provider_plant_id=789
        )
        new = seed_revision(
            connection_id=revision.connection_id,
            revision=2,
            meter_period_start=2,
            code_run_start=1,
            provider_plant_id=789,
            eic=revision.eic,
            connected_at=NOW,
        )
        if unit_changed:
            changed = {"id": 841, "eic": "40W000000000941X", "name": "Changed unit"}
            server.pms_units = [changed]
            server.bulk_rows = [{**changed, "orgId": 502}]
            server.known_units = [changed]
        newer = discover_official_schedule_mapping(
            new.connection_id, new.revision, now=NOW, client=provider, refresh=unit_changed
        )
    assert newer is not None
    initial.refresh_from_db()
    if not unit_changed:
        assert newer == initial
        assert initial.verified_revision_id == new.pk
        assert (initial.ends_before, initial.revoked_at) == (None, None)
        return
    assert newer.connection_revision_id == new.pk
    assert newer.starts_on == TODAY
    assert initial.revoked_by_id is None
    if same_day:
        assert initial.revoked_at is not None
    else:
        assert initial.ends_before == TODAY


def test_reconnect_retry_reuses_only_catalogues_checked_since_the_reconnect(
    trusted: tuple[System, Plant, EpiasConnectionRevision], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, revision = trusted
    server = CatalogServer()
    with httpx.Client(transport=httpx.MockTransport(server.respond)) as http:
        provider = EpiasClient(http, username=USERNAME, password=PASSWORD)
        monkeypatch.setattr(official_schedules, "get_epias_client", lambda: provider)
        assert discover_official_schedule_mapping(
            revision.connection_id, revision.revision, now=NOW, client=provider
        )
        later = NOW + timedelta(hours=1)
        EpiasConnection.objects.filter(pk=revision.connection_id).update(revision=2)
        source = seed_revision(
            connection_id=revision.connection_id,
            revision=2,
            meter_period_start=1,
            code_run_start=1,
            provider_plant_id=revision.provider_plant_id,
            eic=revision.eic,
            connected_at=later,
        )
        enqueue_discovery(later)
        job = ScheduleDiscoveryJob.objects.get(connection_revision=source)
        changed = {"id": 841, "eic": "40W000000000941X"}
        server.pms_units = [changed]
        server.bulk_rows = [{**changed, "orgId": 502}]

        def interrupt() -> None:
            raise httpx.ReadTimeout("Directory unavailable")

        server.before_market_directory = interrupt
        assert not run_official_schedule_discovery(job.pk, now=later)
        job.refresh_from_db()
        assert job.status == "pending"
        server.before_market_directory = lambda: None
        server.calls.clear()
        assert run_official_schedule_discovery(job.pk, now=job.available_at)
        assert [url.rsplit("/", 1)[-1] for url, _ in server.calls] == [
            "organization-list",
            "uevcb-list-bulk",
            "uevcb-list-bulk",
            "uevcb-list-bulk",
        ]
        mapping = OfficialScheduleMapping.objects.get(verified_revision=source)
        assert mapping.units.get().uevcb_eic == changed["eic"]


def test_duplicate_discovery_delivery_returns_its_existing_automatic_mapping(
    trusted: tuple[System, Plant, EpiasConnectionRevision], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, revision = trusted
    server = CatalogServer()
    with httpx.Client(transport=httpx.MockTransport(server.respond)) as http:
        provider = EpiasClient(http, username=USERNAME, password=PASSWORD)
        monkeypatch.setattr(
            "pyracast.metering.official_schedules.get_epias_client", lambda: provider
        )

        def deliver_competing_job() -> None:
            server.before_market_directory = lambda: None
            assert discover_official_schedule_mapping(
                revision.connection_id, revision.revision, now=NOW, client=provider
            )

        publish = official_schedules._publish_discovery

        def before_publish(*args: Any) -> OfficialScheduleMapping | None:
            with patch.object(official_schedules, "_publish_discovery", publish):
                deliver_competing_job()
            return publish(*args)

        with patch.object(official_schedules, "_publish_discovery", before_publish):
            recovered = discover_official_schedule_mapping(
                revision.connection_id, revision.revision, now=NOW, deadline=float("inf")
            )
    assert OfficialScheduleMapping.objects.get() == recovered


def test_historical_archive_rejects_ambiguous_membership_across_organizations(
    trusted: tuple[System, Plant, EpiasConnectionRevision],
) -> None:
    _, _, revision = trusted
    server = CatalogServer()
    second_unit = {"id": 842, "eic": OTHER_EIC, "name": "Second circuit"}
    server.pms_units.append(second_unit)
    server.bulk_rows.append({"orgId": 3, **second_unit})
    with httpx.Client(transport=httpx.MockTransport(server.respond)) as http:
        provider = EpiasClient(http, username=USERNAME, password=PASSWORD)
        mapping = discover_official_schedule_mapping(
            revision.connection_id, revision.revision, now=NOW, client=provider
        )
        assert mapping is not None
        server.bulk_rows.append({"orgId": 3, **server.known_units[0]})
        with pytest.raises(EpiasError, match="epias_schedule_discovery_ambiguous"):
            collect_official_schedule(mapping.pk, YESTERDAY, client=provider)
    assert OfficialScheduleSnapshot.objects.count() == 0
    assert all(not url.endswith("dpp-first-version") for url, _ in server.calls)


def test_untrusted_meter_revision_stops_before_any_provider_request(
    trusted: tuple[System, Plant, EpiasConnectionRevision],
) -> None:
    _, _, verified = trusted
    EpiasConnection.objects.filter(pk=verified.connection_id).update(revision=2)
    revision = seed_revision(
        connection_id=verified.connection_id,
        revision=2,
        meter_period_start=2,
        code_run_start=2,
        provider_plant_id=verified.provider_plant_id,
        eic="unverified",
        connected_at=NOW,
    )
    server = CatalogServer()
    with httpx.Client(transport=httpx.MockTransport(server.respond)) as http:
        provider = EpiasClient(http, username=USERNAME, password=PASSWORD)
        assert (
            discover_official_schedule_mapping(
                revision.connection_id, revision.revision, now=NOW, client=provider
            )
            is None
        )
    assert server.calls == []


def test_explicit_manual_mapping_overrides_but_retains_the_automatic_mapping(
    trusted: tuple[System, Plant, EpiasConnectionRevision],
) -> None:
    system, plant, revision = trusted
    server = CatalogServer()
    with httpx.Client(transport=httpx.MockTransport(server.respond)) as http:
        provider = EpiasClient(http, username=USERNAME, password=PASSWORD)
        mapping = discover_official_schedule_mapping(
            revision.connection_id, revision.revision, now=NOW, client=provider
        )
        assert mapping is not None
        verified = configure_official_schedule(
            plant.pk,
            actor=system.admin,
            starts_on=mapping.starts_on,
            ends_before=None,
            units=(OfficialScheduleUnitInput(502, 841, UNIT_EIC),),
            client=provider,
        )
    mapping.refresh_from_db()
    assert mapping.revoked_at is None
    assert mapping.ends_before is None
    assert verified.source == OfficialScheduleSource.MANUAL
    assert verified.configured_by_id == system.admin.pk
