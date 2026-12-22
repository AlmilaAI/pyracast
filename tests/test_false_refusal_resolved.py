from decimal import Decimal

import pytest

from pyracast.accounts.authorization import Platform
from pyracast.hosted_weather.models import WeatherIncident
from pyracast.method_forecasts.weather_accounts import resolve_weather_incident
from pyracast.openmeteo.client import ExchangeOutcome
from tests.support.api import verified_admin
from tests.support.morning import (
    CATCH_UP,
    GATE_ICON,
    ICON,
    MINUTE,
    REFERENCE,
    TICK,
    TOMORROW,
    WINDOW,
    Morning,
    morning_version,
)
from tests.support.morning import morning as morning
from tests.test_weather_account_lifecycle import SATELLITE, satellite_meter

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize(
    ("resolved_after", "newest_used"),
    [(-9, True), (6, True), (44, True), (50, False)],
    ids=["before-0540", "at-0546", "at-0624", "after-the-window"],
)
def test_a_resolved_refusal_gives_the_morning_its_newest_weather(
    morning: Morning, resolved_after: int, newest_used: bool
) -> None:
    morning.hold_previous()
    morning_version(morning)
    morning.now = REFERENCE - 10 * MINUTE
    handle = satellite_meter().prepare(SATELLITE, morning.now)
    handle.before_send()
    handle.finish(
        ExchangeOutcome(403, Decimal("0.25"), error_code="provider_access_denied"), morning.now
    )
    incident = WeatherIncident.objects.get(status="open", scope="account")
    _, admin = verified_admin()

    def resolve() -> None:
        assert resolve_weather_incident(
            Platform(admin),
            incident.pk,
            expected_generation=incident.generation,
            evidence_kind="provider_clarification",
            evidence_at=morning.now,
            evidence_reference="Ticket 18",
            remedy_note="Provider confirmed access restored.",
        )

    checks = [REFERENCE, *WINDOW[1:], *CATCH_UP]
    resolved_at = REFERENCE + resolved_after * MINUTE
    for check in checks:
        if morning.now < resolved_at <= check:
            assert not morning.received
            morning.now = resolved_at
            resolve()
            morning.cycle(resolved_at)
        morning.cycle(check + TICK)
    newest = morning.rows().filter(target_date=TOMORROW).last()
    assert newest
    used = newest.inputs["target_runs"][ICON]["initialised_at"] == GATE_ICON.isoformat()
    assert used == newest_used
