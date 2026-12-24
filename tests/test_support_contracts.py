from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from tests.support.domain import NOW
from tests.support.epias_api import archive_source, connected_source
from tests.support.invariants import rewritten_archive_rows
from tests.support.metering import connected
from tests.support.settlement_snapshots import settlement

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize(
    ("identity", "expected"),
    [
        (None, {"id": 77, "eic": "40X000000000001R", "name": "Plant"}),
        ({}, {}),
        ({"id": 7}, {"id": 7}),
    ],
)
def test_settlement_fixture_preserves_explicit_provider_identity(
    monkeypatch: pytest.MonkeyPatch,
    identity: dict[str, object] | None,
    expected: dict[str, object],
) -> None:
    _, plant, connection = connected(monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None

    snapshot = settlement(connection, configuration, NOW.date(), identity=identity)

    snapshot.refresh_from_db()
    assert snapshot.provider_plant == expected
    assert snapshot.job.provider_plant == expected


@pytest.mark.parametrize("missing", [False, True])
def test_archived_metering_fixture_records_completion_from_its_readings(missing: bool) -> None:
    connection = connected_source()
    values: dict[int, str | None] = dict.fromkeys(range(24), "1")
    if missing:
        values[12] = None

    snapshot = archive_source(connection, "realtime_generation", values)

    snapshot.refresh_from_db()
    midnight = datetime(2020, 1, 1, tzinfo=ZoneInfo("Europe/Istanbul"))
    hours = {datetime.fromisoformat(row["period_start"]) for row in snapshot.readings}
    absent = [row for row in snapshot.readings if row["total_mwh"] is None]
    assert hours == {midnight + timedelta(hours=hour) for hour in range(24)}
    assert len(snapshot.readings) == 24
    assert len(absent) == int(missing)
    assert snapshot.complete is (not absent)


def test_the_archive_audit_lets_only_a_production_revision_leave_the_current_set() -> None:
    observation: dict[str, object] = {"id": 5, "is_current": True}
    epias: dict[str, object] = {"id": 5, "readings": []}
    before = {
        "plants_productionobservation": {5: observation},
        "metering_epiassnapshot": {5: epias},
    }
    superseded = {**observation, "is_current": False}

    after = {**before, "plants_productionobservation": {5: superseded}}
    rewritten = {**after, "metering_epiassnapshot": {5: {**epias, "readings": [1]}}}

    assert rewritten_archive_rows(before, after) == {}
    assert rewritten_archive_rows(before, rewritten) == {"metering_epiassnapshot": [5]}
