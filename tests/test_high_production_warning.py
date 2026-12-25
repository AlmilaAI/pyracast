"""A plant whose production is higher than its details allow gets its forecast with a warning."""

from datetime import timedelta
from html import unescape
from typing import Any

import pytest
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.test import Client
from django.utils import timezone

from pyracast.method_forecasts.readiness import plants_notices
from pyracast.notifications.jobs import process_notification
from pyracast.plants.capacity import Row
from pyracast.plants.models import MethodIssue
from tests.support.api import verified_admin
from tests.support.delivery_health import health_count
from tests.support.invariants import stored_again
from tests.support.method_email import HOUR, TODAY, TOMORROW, issue
from tests.support.method_email import local_mail as local_mail
from tests.support.method_issues import HISTORY_FROM, TRACKING_ARRAYS, enrol_capacity
from tests.support.notifications import SLOT, attached_sheet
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


def _at_level(level: float) -> dict[str, object]:
    # The mean decides, and a weather centre's run counts in it like a weather model.
    levels = {"icon_global": level - 0.1, "gfs_global": level - 0.1, "ensemble": level + 0.2}
    return {"method": {"levels": levels}}


def _forecast(morning: Morning, level: float, **changes: Any) -> MethodIssue:
    row = morning.publish(SLOT - HOUR)
    return stored_again(row, diagnostics=_at_level(level), **changes)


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


def test_a_sound_level_says_nothing(morning: Morning) -> None:
    # One weather model above the limit does not make the mean high.
    _forecast(morning, 1.13)

    text, html, cells = _sent(morning)

    assert WARNING["en"] not in text + html + "".join(cells)
    assert not _on_forecast(morning)
    assert not _on_technical_details(morning)
    assert health_count("production_above_power", timezone.now()) == 0


def test_a_stopped_plant_names_its_level_in_the_console(morning: Morning) -> None:
    rows = (Row(1, HISTORY_FROM, 100, 100, 28, arrays=TRACKING_ARRAYS),)
    enrol_capacity(morning.facts.plant, morning.system.admin, SLOT - 2 * DAY, rows)
    issue(morning.facts, TODAY, SLOT - DAY, 50, diagnostics=_at_level(1.0))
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


@pytest.mark.parametrize(("level_after", "left"), [(1.0, False), (1.3, True)])
def test_a_corrected_power_ends_the_warning_once_it_fits(
    morning: Morning, level_after: float, left: bool
) -> None:
    row = _forecast(morning, 1.4)
    morning.at(SLOT)
    assert _on_forecast(morning)
    assert _on_technical_details(morning)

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
