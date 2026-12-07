import ast
from datetime import UTC, date, datetime
from importlib.util import find_spec
from pathlib import Path

import pytest
from django.db import DatabaseError, IntegrityError, connection, transaction

from pyracast.method_forecasts.issue import VERSIONS
from pyracast.plants.models import ForecastSeries
from tests.support.method_issues import VERSION, neutral_plant

pytestmark = pytest.mark.django_db(transaction=True)

TODAY = date(2026, 12, 12)
RECORDED = datetime(2026, 12, 11, 20, tzinfo=UTC)
SOLCAST = ForecastSeries.SOLCAST
METHOD = ForecastSeries.OPEN_BLEND_V2


def test_method_series_names_match_the_registered_versions() -> None:
    expected = {VERSION} if find_spec("pyracast.forecast_method.method") is None else set(VERSIONS)
    assert set(ForecastSeries.values) - {SOLCAST} == expected


def test_publication_is_immutable_and_requires_a_known_series(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.models import PublishedSeries

    system, plant = neutral_plant(monkeypatch)
    row = PublishedSeries.objects.create(
        plant=plant,
        series=METHOD,
        first_day=TODAY,
        recorded_at=RECORDED,
        actor=system.admin,
        reason="Start publishing the method",
    )
    with pytest.raises(DatabaseError, match="immutable"), transaction.atomic():
        PublishedSeries.objects.filter(pk=row.pk).update(series=SOLCAST)
    with (
        pytest.raises(DatabaseError, match="immutable"),
        transaction.atomic(),
        connection.cursor() as cursor,
    ):
        cursor.execute("UPDATE plants_publishedseries SET reason = %s", ["Change the reason"])
    with pytest.raises(IntegrityError, match="publishedseries_series_chk"), transaction.atomic():
        PublishedSeries.objects.create(
            plant=plant,
            series="unknown",
            first_day=TODAY,
            recorded_at=RECORDED,
            actor=system.admin,
            reason="Unregistered series",
        )
    row.refresh_from_db()
    assert row.series == VERSION


def test_application_code_never_writes_publication_rows() -> None:
    package = Path(__file__).resolve().parents[1] / "src" / "pyracast"
    writers = []
    for source in package.rglob("*.py"):
        relative = source.relative_to(package)
        if "migrations" in relative.parts:
            continue
        for node in ast.walk(ast.parse(source.read_bytes(), filename=str(relative))):
            if isinstance(node, ast.Call) and (
                ast.unparse(node.func) == "PublishedSeries"
                or ast.unparse(node.func)
                in {
                    f"PublishedSeries.objects.{method}"
                    for method in ("create", "bulk_create", "get_or_create", "update_or_create")
                }
            ):
                writers.append(relative.as_posix())
    assert writers == []
