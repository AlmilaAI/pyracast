from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any, NoReturn

import pytest
from django.db import connections
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models import QuerySet
from django.db.models.sql.query import Query

from pyracast.background.deadlines import LEASE
from pyracast.method_forecasts import past_delivery
from pyracast.method_forecasts.models import KeptPast


class _OfflinePostgres(DatabaseWrapper):
    def get_new_connection(self, conn_params: Any) -> NoReturn:
        raise AssertionError("offline SQL compilation must not open a database connection")

    def get_autocommit(self) -> bool:
        return False


def _compile_offline(query: Query) -> str:
    database = _OfflinePostgres(connections["default"].settings_dict.copy())
    database.__dict__["pg_version"] = 190000
    sql, _params = query.get_compiler(connection=database).as_sql()
    assert isinstance(sql, str)
    return sql


def _selected_columns(sql: str) -> list[str]:
    prefix = "SELECT "
    assert sql.startswith(prefix)
    projection = sql[len(prefix) :].split(" FROM ", 1)[0]
    return [column.strip() for column in projection.split(",")]


def test_claim_projects_only_id_lease_and_scheduling_fields_without_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[Query] = []

    def capture(queryset: QuerySet[Any]) -> None:
        captured.append(queryset.query.clone())
        queryset._result_cache = []

    monkeypatch.setattr(past_delivery, "storage", nullcontext)
    monkeypatch.setattr(past_delivery, "try_admission_lock", lambda: True)
    monkeypatch.setattr(past_delivery, "may_claim_background", lambda *_: True)
    monkeypatch.setattr(QuerySet, "_fetch_all", capture)

    now = datetime(2026, 12, 29, 13, 0, tzinfo=UTC)
    assert past_delivery._claim(42, now) is None
    assert len(captured) == 1

    sql = _compile_offline(captured[0])
    assert _selected_columns(sql) == [
        '"method_forecasts_keptpast"."id"',
        '"method_forecasts_keptpast"."plant_id"',
        '"method_forecasts_keptpast"."due_at"',
        '"method_forecasts_keptpast"."lease_expires_at"',
    ]
    assert '"body"' not in sql
    assert "FOR UPDATE SKIP LOCKED" in sql


def test_claim_updates_lease_and_due_at_on_deferred_row_without_loading_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 29, 13, 0, tzinfo=UTC)
    claimed_row = KeptPast.from_db(
        "default",
        ["id", "plant_id", "due_at", "lease_expires_at"],
        [42, 7, now, None],
    )
    saved_update_fields: list[list[str]] = []

    def fake_fetch(queryset: QuerySet[Any]) -> None:
        queryset._result_cache = [claimed_row]

    def fake_save(self: KeptPast, *, update_fields: list[str] | None = None, **_: object) -> None:
        assert update_fields is not None
        assert not (set(update_fields) & self.get_deferred_fields())
        saved_update_fields.append(list(update_fields))

    monkeypatch.setattr(past_delivery, "storage", nullcontext)
    monkeypatch.setattr(past_delivery, "try_admission_lock", lambda: True)
    monkeypatch.setattr(past_delivery, "may_claim_background", lambda *_: True)
    monkeypatch.setattr(QuerySet, "_fetch_all", fake_fetch)
    monkeypatch.setattr(KeptPast, "save", fake_save)

    result = past_delivery._claim(42, now)
    assert result is claimed_row
    assert result.pk == 42
    assert result.plant_id == 7
    assert result.lease_expires_at == now + LEASE
    assert result.due_at == now + past_delivery._RETRY_AFTER
    assert saved_update_fields == [["lease_expires_at", "due_at"]]
    assert "body" in result.get_deferred_fields()
