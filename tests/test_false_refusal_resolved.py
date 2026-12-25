from collections.abc import Callable

import pytest

from pyracast.accounts.authorization import Platform
from pyracast.method_forecasts.weather_accounts import resolve_weather_incident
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
from tests.support.weather_accounts import refuse_account

pytestmark = pytest.mark.django_db(transaction=True)


def _refused(morning: Morning) -> Callable[[], None]:
    morning.now = REFERENCE - 10 * MINUTE
    incident = refuse_account(morning.now)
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

    return resolve


def _used_newest(morning: Morning) -> bool:
    newest = morning.rows().filter(target_date=TOMORROW).last()
    assert newest
    return bool(newest.inputs["target_runs"][ICON]["initialised_at"] == GATE_ICON.isoformat())


@pytest.mark.usefixtures("paid_road_only")
@pytest.mark.parametrize(
    "resolved_after",
    [-9, 6, 44, 50],
    ids=["before-0540", "at-0546", "at-0624", "after-the-window"],
)
def test_a_resolved_refusal_gives_the_morning_its_newest_weather(
    morning: Morning, resolved_after: int
) -> None:
    morning.hold_previous()
    morning_version(morning)
    resolve = _refused(morning)
    checks = [REFERENCE, *WINDOW[1:], *CATCH_UP]
    resolved_at = REFERENCE + resolved_after * MINUTE
    for check in checks:
        if morning.now < resolved_at <= check:
            assert not morning.received
            morning.now = resolved_at
            resolve()
            morning.cycle(resolved_at)
        morning.cycle(check + TICK)
    assert _used_newest(morning)
# Run once beside this change.
