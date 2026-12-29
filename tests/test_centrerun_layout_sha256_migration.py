from datetime import UTC, date, datetime
from hashlib import sha256

import pytest
from django.db import connections
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.migrations.executor import MigrationExecutor

from pyracast.weather_centres.runs import Road, Source
from tests.support.disposable_database import disposable_database

pytestmark = pytest.mark.django_db(transaction=True)

BEFORE = [("weather_centres", "0006_weathernext_renewal")]
AFTER = [("weather_centres", "0007_centrerun_layout_sha256")]
NOW = datetime(2026, 6, 15, 6, 0, tzinfo=UTC)
DAY = date(2026, 6, 15)


def _column_metadata(conn: BaseDatabaseWrapper) -> tuple[str, bool, str, str] | None:
    with conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT format_type(a.atttypid, a.atttypmod),
                   a.attnotnull,
                   a.attgenerated::text,
                   coalesce(pg_get_expr(ad.adbin, ad.adrelid), '')
            FROM pg_attribute a
            JOIN pg_class c ON c.oid = a.attrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            LEFT JOIN pg_attrdef ad ON ad.adrelid = a.attrelid AND ad.adnum = a.attnum
            WHERE n.nspname = current_schema()
              AND c.relname = 'weather_centres_centrerun'
              AND a.attname = 'layout_sha256'
              AND NOT a.attisdropped
            """
        )
        row = cursor.fetchone()
    if row is None:
        return None
    return (str(row[0]), bool(row[1]), str(row[2]), str(row[3]))


def test_centrerun_layout_sha256_migration_runs_cleanly_on_an_empty_database() -> None:
    with disposable_database("layout_sha_empty") as alias:
        conn = connections[alias]
        executor = MigrationExecutor(conn)
        executor.migrate(executor.loader.graph.leaf_nodes())
        assert _column_metadata(conn) == (
            "bytea",
            True,
            "s",
            "sha256(jsonb_send(layout))",
        )


def test_centrerun_layout_sha256_migration_backfills_existing_rows_including_toasted_layouts() -> (
    None
):
    with disposable_database("layout_sha_filled") as alias:
        conn = connections[alias]
        executor = MigrationExecutor(conn)
        targets = [
            node for node in executor.loader.graph.leaf_nodes() if node[0] != "weather_centres"
        ] + BEFORE
        executor.migrate(targets)
        assert _column_metadata(conn) is None

        old = MigrationExecutor(conn).loader.project_state(targets).apps
        centre_run = old.get_model("weather_centres", "CentreRun")
        payload = b"compressed-grid-values"
        digest = sha256(payload).hexdigest()
        toasted_layout = {
            "shape": [1, 24],
            "per_unit": 100,
            "points": [
                [round(36.0 + i * 0.0017, 6), round(27.0 + i * 0.0023, 6)] for i in range(1500)
            ],
        }
        empty_row = centre_run.objects.using(alias).create(
            source=Source.ICON.value,
            starts_at=NOW,
            part=0,
            day=DAY,
            gap="missing",
            road="",
            read_at=NOW,
            layout={},
        )
        nested_row = centre_run.objects.using(alias).create(
            source=Source.ENSEMBLE.value,
            starts_at=NOW,
            part=0,
            day=DAY,
            gap="",
            road=Road.AWS.value,
            published_at=NOW,
            first_seen_at=NOW,
            read_at=NOW,
            layout={"shape": [1, 24], "per_unit": 100, "points": [[39.0, 32.0]]},
            sha256=digest,
            content=payload,
        )
        toasted_row = centre_run.objects.using(alias).create(
            source=Source.WEATHERNEXT.value,
            starts_at=NOW,
            part=0,
            day=DAY,
            gap="",
            road=Road.AWS.value,
            published_at=NOW,
            first_seen_at=NOW,
            read_at=NOW,
            layout=toasted_layout,
            sha256=digest,
            content=payload,
        )

        MigrationExecutor(conn).migrate(AFTER)
        assert _column_metadata(conn) == (
            "bytea",
            True,
            "s",
            "sha256(jsonb_send(layout))",
        )

        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, layout_sha256, sha256(jsonb_send(layout)), pg_column_size(layout)
                FROM weather_centres_centrerun
                ORDER BY id
                """
            )
            rows = cursor.fetchall()

        assert len(rows) == 3
        by_id = {int(row[0]): (bytes(row[1]), bytes(row[2]), int(row[3])) for row in rows}
        for row_id in (empty_row.pk, nested_row.pk, toasted_row.pk):
            stored, expected, _ = by_id[row_id]
            assert len(stored) == 32
            assert stored == expected
        assert len({by_id[row_id][0] for row_id in by_id}) == 3
        assert by_id[toasted_row.pk][2] > 8192
