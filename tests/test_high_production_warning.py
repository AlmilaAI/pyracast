"""A plant whose production is higher than its details allow gets its forecast with a warning."""

from datetime import timedelta
from html import unescape
from typing import Any

import pytest
from django.conf import LazySettings
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.test import Client
from django.utils import timezone

from pyracast.accounts.models import Tenant
from pyracast.forecast_method.contract import Member
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.method_forecasts.power_level import WARNED_LEVEL
from pyracast.method_forecasts.readiness import plants_notices
from pyracast.notifications.event_messages import missing_forecast_step
from pyracast.notifications.jobs import process_notification
from pyracast.plants.capacity import Row
from pyracast.plants.models import ForecastUpdateState, MethodIssue, MethodIssueVersion
from tests.support.api import verified_admin
from tests.support.delivery_health import health_count
from tests.support.forecast_replay import (
    ReplayPlant,
    hourly_method,
    replay_plant,
    without_reconcile_time_budget,
)
from tests.support.invariants import stored_again
from tests.support.method_email import HOUR, TODAY, TOMORROW, issue
from tests.support.method_email import local_mail as local_mail
from tests.support.method_issues import (
    HISTORY_FROM,
    LIVE_SLOT,
    TRACKING_ARRAYS,
    VERSION,
    count_stations,
    enrol_capacity,
)
from tests.support.notifications import SLOT, attached_sheet
from tests.support.pinned_losses import pinned
from tests.support.updated_forecast_mail import MINUTE, Morning, lowered_version
from tests.support.updated_forecast_mail import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)

DAY = timedelta(days=1)
WARNING = {
    "en": "Production is higher than the plant's details allow. Check the panel power (DC), panel "
    "direction, meter point and the unit of the production values.",
    "tr": "Üretim, santral bilgilerine göre fazla yüksek. Panel gücünü (DC), panel yönünü, ölçüm "
    "noktas\u0131n\u0131 ve üretim değerlerinin birimini kontrol edin.",
}


def _at_level(level: float, *, equipment_out: bool = False) -> dict[str, object]:
    # The mean decides, and a weather centre's run counts in it like a weather model.
    levels = {"icon_global": level - 0.1, "gfs_global": level - 0.1, "ensemble": level + 0.2}
    return {"method": {"levels": levels}, "equipment_out": equipment_out}


def _forecast(morning: Morning, level: float, *, equipment_out: bool = False) -> MethodIssue:
    row = morning.publish(SLOT - HOUR)
    return stored_again(row, diagnostics=_at_level(level, equipment_out=equipment_out))


def _read(morning: Morning, path: str) -> dict[str, Any]:
    client = Client()
    client.force_login(morning.system.member)
    answer: dict[str, Any] = client.get(
        f"/api/tenants/{morning.system.tenant.pk}/{path}", {"date": TOMORROW.isoformat()}
    ).json()
    return answer


def _page(morning: Morning) -> dict[str, Any]:
    region = morning.system.region.pk
    return _read(morning, f"regions/{region}/plants/{morning.facts.plant_id}/forecast/")


def _above_power(reasons: list[dict[str, Any]]) -> bool:
    return any(reason["code"] == "production_above_power" for reason in reasons)


def _on_forecast(morning: Morning) -> bool:
    page = _page(morning)
    assert page["result"] is not None
    return _above_power(page["forecast_reasons"])


def _on_technical_details(morning: Morning) -> bool:
    (site,) = _read(morning, "sites/")["results"]
    region = morning.system.region.pk
    (plant,) = _read(morning, f"regions/{region}/plants/")["results"]
    shown = _above_power(site["plant"]["parameters"]["forecast_reasons"])
    assert _above_power(plant["parameters"]["forecast_reasons"]) == shown
    return shown


def _console(issue: str) -> str:
    client, _ = verified_admin()
    return unescape(client.get("/admin/plants/", {"issue": issue}).content.decode())


def _sent(morning: Morning) -> tuple[str, str, list[str]]:
    row = morning.regular()
    assert process_notification(row.pk, SLOT)
    message = mail.outbox[-1]
    assert isinstance(message, EmailMultiAlternatives)
    cells = [str(cell) for line in attached_sheet(message).values for cell in line if cell]
    return str(message.body), unescape(str(message.alternatives[0][0])), cells


@pytest.mark.parametrize("language", ["en", "tr"])
def test_a_high_level_warns_wherever_the_forecast_is_read(morning: Morning, language: str) -> None:
    morning.configure(SLOT - DAY, language=language)
    _forecast(morning, 1.3)

    text, html, cells = _sent(morning)

    warning = WARNING[language]
    details = f"plants/{morning.system.region.pk}/settings/?view=configuration"
    for body in (text, html):
        assert body.count(warning) == 1
        assert details in body
    assert warning in cells
    assert len(mail.outbox) == 1
    assert _on_forecast(morning)
    assert _on_technical_details(morning)
    assert health_count("production_above_power", timezone.now()) == 1
    assert "level 1.30" in _console("production_above_power")


OUTAGE = {
    "en": "Production is higher than the recorded outage allows.",
    "tr": "Üretim, kay\u0131tl\u0131 kesintiye göre fazla yüksek.",
}


def _shown_codes(morning: Morning) -> set[str]:
    (site,) = _read(morning, "sites/")["results"]
    return {
        reason["code"]
        for reasons in (
            _page(morning)["forecast_reasons"],
            site["plant"]["parameters"]["forecast_reasons"],
        )
        for reason in reasons
        if reason["code"].startswith("production_above_")
    }


@pytest.mark.parametrize("language", ["en", "tr"])
def test_a_high_level_during_a_loss_names_the_loss_and_not_the_details(
    morning: Morning, language: str
) -> None:
    morning.configure(SLOT - DAY, language=language)
    loss = morning.outage(SLOT - 2 * HOUR, effect="reduced_capacity", kind="panels")
    pinned(_forecast(morning, 1.3, equipment_out=True), loss)

    text, html, cells = _sent(morning)

    for body in (text, html):
        assert body.count(OUTAGE[language]) == 1
        assert WARNING[language] not in body
        assert f"plants/{morning.system.region.pk}/outages/" in body
    assert OUTAGE[language] in cells
    assert _shown_codes(morning) == {"production_above_outage"}
    assert health_count("production_above_power", timezone.now()) == 1
    assert "than the recorded outage allows: level 1.30." in _console("production_above_power")


def test_a_plant_stopped_by_its_level_during_a_loss_names_the_loss(morning: Morning) -> None:
    _forecast_for_today_only(morning)
    issue(
        morning.facts,
        TOMORROW,
        SLOT - HOUR,
        50,
        status="facts_incomplete",
        diagnostics=_at_level(1.58, equipment_out=True),
    )
    morning.at(SLOT)
    assert _page(morning)["result"] is None
    assert _shown_codes(morning) == {"production_above_outage"}


def test_a_loss_recorded_after_the_calculation_is_not_named(morning: Morning) -> None:
    _forecast(morning, 1.3)
    morning.outage(SLOT - MINUTE, effect="reduced_capacity", kind="panels")
    morning.at(SLOT)
    assert _shown_codes(morning) == {"production_above_power"}


def test_a_missing_forecast_that_does_not_know_whether_a_loss_ran_blames_nothing(
    morning: Morning,
) -> None:
    _forecast_for_today_only(morning)
    levels = {"method": _at_level(1.58)["method"]}
    issue(
        morning.facts,
        TOMORROW,
        SLOT - HOUR,
        50,
        status="facts_incomplete",
        diagnostics=levels,
    )
    morning.at(SLOT)
    page = _page(morning)
    assert (page["result"], page["forecast_reasons"]) == (None, [])
    assert _shown_codes(morning) == set()
    assert missing_forecast_step(morning.facts.plant, TOMORROW, SLOT) is None


def test_a_forecast_that_does_not_know_whether_a_loss_ran_says_nothing(morning: Morning) -> None:
    stored_again(morning.publish(SLOT - HOUR), diagnostics={"method": _at_level(1.3)["method"]})
    text, html, _ = _sent(morning)
    assert "Production is higher" not in text + html
    assert _shown_codes(morning) == set()


@pytest.mark.parametrize(
    ("record", "running"),
    [
        pytest.param({"effect": "stations_out", "stations_out": [3, 4]}, True, id="stations"),
        pytest.param({"effect": "reduced_capacity", "panels_mw": 60}, True, id="panels"),
        pytest.param(
            {"effect": "reduced_capacity", "panels_mw": 60, "end": LIVE_SLOT - 2 * HOUR},
            False,
            id="over",
        ),
        pytest.param({"effect": "plant_stopped"}, False, id="whole-stop"),
        pytest.param(None, False, id="none"),
    ],
)
def test_a_calculation_keeps_whether_stations_or_panels_were_out(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    record: dict[str, Any] | None,
    running: bool,
) -> None:
    replay = _calculated_plant(monkeypatch, settings)
    if record is not None:
        known = dict(record)
        end = known.pop("end", None)
        replay.outage(LIVE_SLOT - DAY, end, recorded_at=LIVE_SLOT - HOUR, **known)
    replay.morning()
    assert replay.issue_on(LIVE_SLOT.date() + DAY).diagnostics["equipment_out"] is running


def test_a_version_keeps_the_loss_that_its_calculation_saw(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    replay = _calculated_plant(monkeypatch, settings)
    replay.morning()
    entered = LIVE_SLOT + HOUR
    replay.outage(
        LIVE_SLOT - DAY, None, recorded_at=entered, effect="stations_out", stations_out=[3, 4]
    )
    with without_reconcile_time_budget():
        reconcile_forecast_updates(entered)
    for update in ForecastUpdateState.objects.filter(plant=replay.plant):
        deliver_forecast_update(update.pk, bypass_admission=True)
    first = replay.issue_on(LIVE_SLOT.date() + DAY)
    version = MethodIssueVersion.objects.get(issue=first)
    kept = [row.diagnostics["equipment_out"] for row in (first, version)]
    assert kept == [False, True]


def _calculated_plant(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> ReplayPlant:
    replay = replay_plant(monkeypatch, settings)
    count_stations(replay.plant, replay.system.admin, LIVE_SLOT - 5 * DAY, count=28)
    replay.issue_with(hourly_method(VERSION, None))
    for day in (LIVE_SLOT.date(), LIVE_SLOT.date() + DAY):
        replay.named_runs(day, (Member.ICON_GLOBAL, Member.GFS), LIVE_SLOT - HOUR)
    return replay


def test_a_sound_level_says_nothing(morning: Morning) -> None:
    # One weather model above the limit does not make the mean high.
    _forecast(morning, 1.13)

    text, html, cells = _sent(morning)

    assert WARNING["en"] not in text + html + "".join(cells)
    assert not _on_forecast(morning)
    assert not _on_technical_details(morning)
    assert health_count("production_above_power", timezone.now()) == 0


def _forecast_for_today_only(morning: Morning) -> None:
    rows = (Row(1, HISTORY_FROM, 100, 100, 28, arrays=TRACKING_ARRAYS),)
    enrol_capacity(morning.facts.plant, morning.system.admin, SLOT - 2 * DAY, rows)
    issue(morning.facts, TODAY, SLOT - DAY, 50, diagnostics=_at_level(1.0))


def test_a_stopped_plant_names_its_level_in_the_console(morning: Morning) -> None:
    _forecast_for_today_only(morning)
    issue(
        morning.facts,
        TOMORROW,
        SLOT - HOUR,
        50,
        status="facts_incomplete",
        diagnostics=_at_level(1.58),
    )
    morning.at(SLOT)

    page = _page(morning)

    assert page["result"] is None
    assert _above_power(page["forecast_reasons"])
    assert _on_technical_details(morning)
    for listing in ("production_above_power", "tomorrow_missing"):
        assert "level 1.58" in _console(listing)


def test_the_console_names_no_level_of_another_day_for_tomorrow(morning: Morning) -> None:
    _forecast_for_today_only(morning)
    issue(morning.facts, TOMORROW, SLOT - HOUR, 50, status="too_few_members")
    refused = _at_level(1.58)
    after = TOMORROW + DAY
    issue(morning.facts, after, SLOT - HOUR, 50, status="facts_incomplete", diagnostics=refused)
    morning.at(SLOT)

    assert "level 1.58" in _console("production_above_power")
    missing = _console("tomorrow_missing")
    assert "No new forecast for" in missing
    assert "level 1.58" not in missing


def test_the_console_lists_the_plants_it_counts(morning: Morning) -> None:
    _forecast(morning, 1.3)
    morning.at(SLOT)
    assert "level 1.30" in _console("production_above_power")

    Tenant.objects.filter(pk=morning.system.tenant.pk).update(is_internal=True)

    assert health_count("production_above_power", timezone.now()) == 0
    assert "level 1.30" not in _console("production_above_power")


@pytest.mark.parametrize(
    ("level_before", "level_after", "left"),
    [(1.4, 1.0, False), (1.4, 1.3, True), (1.0, 1.3, True)],
)
def test_the_warning_follows_a_corrected_power(
    morning: Morning, level_before: float, level_after: float, left: bool
) -> None:
    row = _forecast(morning, level_before)
    morning.at(SLOT)
    warned = level_before > WARNED_LEVEL
    assert _on_forecast(morning) == _on_technical_details(morning) == warned

    corrected = enrol_capacity(
        row.plant, morning.system.admin, SLOT, (Row(1, HISTORY_FROM, 100, 130, 28),)
    )
    version = lowered_version(row, SLOT + MINUTE)
    stored_again(version, capacity=corrected, diagnostics=_at_level(level_after))
    morning.at(SLOT + 2 * MINUTE)

    assert _on_forecast(morning) == _on_technical_details(morning) == left
    assert health_count("production_above_power", timezone.now()) == left


def test_a_warned_day_beside_a_stopped_one_is_one_notice(morning: Morning) -> None:
    _forecast(morning, 1.3)
    after = TOMORROW + DAY
    refused = _at_level(1.58)
    issue(morning.facts, after, SLOT - HOUR, 50, status="facts_incomplete", diagnostics=refused)
    morning.at(SLOT)

    notices = plants_notices([morning.facts.plant], now=SLOT)[morning.facts.plant_id]

    assert [reason.mean_level for reason in notices if reason.mean_level] == [1.58]


def test_the_email_leaves_without_a_warning_that_cannot_be_read(
    morning: Morning, caplog: pytest.LogCaptureFixture
) -> None:
    row = _forecast(morning, 1.3)
    stored_again(row, diagnostics={"method": {"levels": {"icon_global": "damaged"}}})

    text, html, _ = _sent(morning)

    assert WARNING["en"] not in text + html
    assert "100.00 MWh" in text
    assert "details_warning_failed" in caplog.text
