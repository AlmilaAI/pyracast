import json
import logging
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import pytest

from pyracast.accounts.audit import logger as security_logger
from pyracast.accounts.models import Tenant
from pyracast.deletion_record import (
    Counted,
    Deleted,
    Deletion,
    LiveScore,
    deletion_of,
    deletion_records,
    record_deletion,
)
from pyracast.method_forecasts.as_issued_reads import as_issued_report, live_score
from pyracast.plants.models import Plant
from tests.support.domain import NOW, make_system
from tests.support.meter_periods import meter_source
from tests.support.provisional_measurements import acquisition
from tests.support.series_reads import SeriesReads, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)


def _at(offset: int, clock: time) -> datetime:
    return datetime.combine(local_day(offset), clock, ZoneInfo("Europe/Istanbul"))


def test_a_record_keeps_what_was_deleted_and_leaves_a_security_line(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    system = make_system()
    monkeypatch.setattr(security_logger, "handlers", [caplog.handler])
    deletion = Deletion(
        kind=Deleted.LIVE_FORECASTS,
        tenant_id=system.tenant.pk,
        workspace=system.tenant.name,
        object_id=7,
        name="Güneş 1",
        asked_by="Firma, telefonla",
        counts={Counted.LIVE_DAYS: 3},
        first_day=date(2026, 12, 1),
        last_day=date(2026, 12, 3),
        live_score=LiveScore(3, 27, 12.5, 140.25),
    )

    with caplog.at_level(logging.INFO, logger=security_logger.name):
        record_deletion(system.admin, deletion)
    record_deletion(
        system.admin,
        Deletion(
            kind=Deleted.WORKSPACE,
            tenant_id=system.tenant.pk,
            workspace=system.tenant.name,
            object_id=system.tenant.pk,
            name=system.tenant.name,
        ),
    )

    workspace, forecasts = deletion_records()
    assert deletion_of(forecasts) == deletion
    assert forecasts.user == system.admin
    assert deletion_of(workspace).live_score is None
    assert workspace.content_type is not None
    assert workspace.content_type.model_class() is Tenant
    line = json.loads(caplog.records[0].getMessage())
    assert line["event"] == "data_deleted"
    assert (line["user_id"], line["tenant_id"], line["target_id"], line["count"]) == (
        system.admin.pk,
        system.tenant.pk,
        7,
        3,
    )
    assert line["reason"] == "live_forecasts"
    assert "Güneş" not in str(line)


def test_the_score_of_live_days_is_the_one_our_report_shows(series_reads: SeriesReads) -> None:
    read = series_reads
    source = meter_source(read.plant, read.system.member)
    assert read.plant.current_configuration is not None
    for offset in (-3, -2, -1):
        acquisition(
            (read.plant.current_configuration, source),
            "settlement_injection",
            day=local_day(offset),
            values=["19"] * 24,
        )
    morning = time(8, 50)
    for offset in (-3, -1):
        read.issue(offset, issued_at=_at(offset - 1, morning), slot_at=_at(offset - 1, morning))
    read.retrospective(-2, morning)
    plant = Plant.objects.select_related("region").get(pk=read.plant.pk)

    score = live_score(plant, {local_day(-3), local_day(-1)}, NOW)

    shown = as_issued_report(plant, local_day(-3), local_day(-1), NOW).decisions["15:30"].forecast
    assert score is not None
    assert shown.forecast is not None
    assert (score.days, score.hours) == (shown.days, shown.hours) == (2, shown.hours)
    assert score.output_mwh == 19 * score.hours
    assert score.absolute_error_mwh == pytest.approx(
        shown.forecast.mae_mwh * shown.hours, abs=0.0001 * shown.hours
    )
    assert live_score(plant, set(), NOW) is None
