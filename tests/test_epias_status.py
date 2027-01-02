from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User

from pyracast.accounts.authorization import Member
from pyracast.metering.models import EpiasCollectionJob, EpiasConnection, EpiasSnapshot
from pyracast.metering.status import (
    connection_reading_days,
    production_source,
)
from pyracast.plants.models import Plant
from tests.support.epias import PLANT
from tests.support.immutable_rows import replace_rows
from tests.support.meter_periods import seed_activation
from tests.support.plant_api import setup_plant

pytestmark = pytest.mark.django_db(transaction=True)
LAST_NIGHT = datetime(2026, 11, 9, 21, tzinfo=UTC)
NIGHT_BEFORE = LAST_NIGHT - timedelta(days=1)


class Source:
    def __init__(self) -> None:
        client, _, plant = setup_plant()
        self.member = User.objects.get(pk=client.session["_auth_user_id"])
        self.plant = Plant.objects.get(pk=plant["id"])
        self.connection: EpiasConnection | None = None

    def connect(self) -> EpiasConnection:
        assert PLANT.eic is not None
        self.connection = EpiasConnection.objects.create(
            plant=self.plant,
            provider_plant_id=PLANT.id,
            eic=PLANT.eic,
            name=PLANT.name,
            connected_by=self.member,
        )
        return self.connection

    def job(
        self,
        day: date,
        status: str,
        batch: datetime,
        *,
        complete: bool | None = None,
        readings: list[object] | None = None,
    ) -> EpiasCollectionJob:
        connection, configuration = self.connection, self.plant.current_configuration
        assert connection is not None
        assert configuration is not None
        provider = {"id": connection.provider_plant_id, "eic": connection.eic}
        job = EpiasCollectionJob.objects.create(
            plant=self.plant,
            connection=connection,
            configuration=configuration,
            connection_revision=connection.revision,
            provider_plant=provider,
            target_date=day,
            scheduled_for=batch,
            available_at=batch,
            status=status,
        )
        if complete is not None:
            EpiasSnapshot.objects.create(
                job=job,
                attempt=1,
                connection=connection,
                configuration=job.configuration,
                provider_plant=provider,
                target_date=day,
                collected_at=batch,
                available_at=batch,
                readings=readings if readings is not None else [{"total_mwh": "1"}],
                raw_payload={},
                content_sha256="a" * 64,
                complete=complete,
            )
        return job


def test_a_connected_source_waits_for_a_current_configuration() -> None:
    source = Source()
    source.connect()
    Plant.objects.filter(pk=source.plant.pk).update(current_configuration=None)
    result = production_source(source.plant.pk, access=Member(source.member))
    assert (result.connected, result.update_failed) == (True, False)
    assert (
        connection_reading_days(EpiasConnection.objects.get(plant=source.plant), LAST_NIGHT)
        == set()
    )


def test_connection_days_count_only_reported_nonnegative_energy_with_valid_bounds() -> None:
    source = Source()
    connection = source.connect()
    configuration = source.plant.current_configuration
    assert configuration is not None
    day = configuration.production_start
    start = datetime.combine(day, time(), ZoneInfo(configuration.timezone))
    batch = start + timedelta(days=7)

    def reading(offset: int, energy: object) -> dict[str, object]:
        begin = start + timedelta(days=offset)
        return {
            "period_start": begin.isoformat(),
            "period_end": (begin + timedelta(hours=1)).isoformat(),
            "total_mwh": energy,
        }

    source.job(
        day,
        "succeeded",
        batch,
        complete=False,
        readings=[
            reading(0, "0"),
            reading(1, None),
            reading(2, "-1"),
            reading(3, "NaN"),
            reading(4, "1") | {"reported": False},
            reading(5, "1") | {"period_end": "invalid"},
            reading(6, "1") | {"period_start": "invalid"},
            reading(7, "1"),
            reading(-1, "1"),
            "malformed reading",
        ],
    )

    assert connection_reading_days(connection, batch) == {day}


@pytest.mark.parametrize("state", ["disabled", "previous", "invalid", "outside", "generation"])
def test_console_reading_days_follow_the_enabled_meter_period_independently_of_basis(
    monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    from pyracast.local_time import local_day_bounds
    from pyracast.method_forecasts.weather_history_eligibility import (
        MeterEvidenceWindow,
        batched_meter_evidence,
    )
    from pyracast.plants.measurements import (
        meter_hours_by_source,
        select_measurements,
        select_plant_meter,
    )
    from pyracast.plants.models import PlantConfiguration
    from tests.support.domain import NOW
    from tests.support.method_issues import neutral_plant
    from tests.support.production_changes import provider
    from tests.support.provisional_measurements import DAY, acquisition, hourly_readings

    system, plant = neutral_plant(monkeypatch)
    link = provider(system, plant)
    config = plant.current_configuration
    assert config is not None
    pair = (config, link)
    if state == "generation":
        replace_rows(
            PlantConfiguration.objects.filter(pk=config.pk), measurement_basis="ac_generation"
        )
        config.refresh_from_db()
    acquisition(
        pair,
        complete=True,
        normalization_policy="unknown" if state == "invalid" else "hour-start-istanbul-v1",
    )
    if state == "disabled":
        EpiasConnection.objects.filter(pk=link.pk).update(enabled=False)
    if state == "previous":
        EpiasConnection.objects.filter(pk=link.pk).update(
            revision=2, provider_plant_id=link.provider_plant_id + 1
        )
        link.refresh_from_db()
        seed_activation(link, NOW)
    if state == "generation":
        acquisition(pair, minute=1, values=["0"])
    if state == "outside":
        acquisition(pair, minute=1, readings=hourly_readings(["0"], DAY + timedelta(days=1)))
    link.refresh_from_db()
    start, end = local_day_bounds(DAY, config.timezone)
    if state in ("previous", "disabled", "generation"):
        assert select_measurements(config, start, end, NOW) == ([], [])
        assert select_plant_meter(plant, start, end, NOW) == ([], 0)
        assert not meter_hours_by_source(plant, start, end, NOW).provisional
    if state == "generation":
        window = MeterEvidenceWindow(config.pk, config.measurement_basis, DAY, DAY, start, end)
        assert not batched_meter_evidence({plant.pk: window}, NOW, {plant.pk: plant})[
            plant.pk
        ].expected
    assert connection_reading_days(link, NOW) == (
        {DAY} if state in ("outside", "generation") else set()
    )


@pytest.mark.parametrize("basis", ["net_export", "ac_generation"])
def test_console_shows_collected_days_in_both_languages_for_each_basis(
    monkeypatch: pytest.MonkeyPatch, basis: str
) -> None:
    from django.urls import reverse

    from pyracast.plants.models import PlantConfiguration
    from tests.support.api import verified_admin
    from tests.support.plant_operations import make_plant
    from tests.support.production_changes import provider
    from tests.support.provisional_measurements import acquisition

    system, plant = make_plant(monkeypatch)
    config = plant.current_configuration
    replace_rows(PlantConfiguration.objects.filter(pk=config.pk), measurement_basis=basis)
    config.refresh_from_db()
    pair = config, provider(system, plant)
    acquisition(pair, complete=True)
    acquisition(pair, minute=1, values=["0"])
    admin, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(plant.region_id,))
    for language, summary in (("en", "1 day · latest 1"), ("tr", "1 gün · son gün 1")):
        page = admin.get(url, headers={"Accept-Language": language})
        assert page.status_code == 200
        assert summary in page.content.decode()


def test_console_counts_only_local_days_since_production_began() -> None:
    from pyracast.plants.models import PlantConfiguration
    from tests.support.provisional_measurements import hourly_readings

    source = Source()
    link = source.connect()
    config = source.plant.current_configuration
    assert config is not None
    replace_rows(PlantConfiguration.objects.filter(pk=config.pk), timezone="UTC")
    config.refresh_from_db()
    first = config.production_start
    cutoff = datetime.combine(first, time(12), UTC)
    source.job(
        first,
        "succeeded",
        cutoff,
        complete=False,
        readings=[*hourly_readings(["0"] * 4, first)],
    )
    assert connection_reading_days(link, cutoff) == {first}
