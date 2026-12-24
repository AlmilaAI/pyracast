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
    ("resolved_after", "newest_used"),
    [(-9, True), (6, True), (44, True), (50, False)],
    ids=["before-0540", "at-0546", "at-0624", "after-the-window"],
)
def test_a_resolved_refusal_gives_the_morning_its_newest_weather(
    morning: Morning, resolved_after: int, newest_used: bool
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
    assert _used_newest(morning) == newest_used


@pytest.mark.usefixtures("paid_road_only")
@pytest.mark.parametrize("fails", [False, True], ids=["running", "waiting-to-retry"])
def test_a_refusal_resolved_before_the_job_ends_gives_the_morning_its_newest_weather(
    morning: Morning, fails: bool
) -> None:
    pending = [None]

    def during_the_computation() -> None:
        if pending:
            pending.clear()
            if fails:
                raise ValueError
            resolve()

    morning.hold_previous()
    morning_version(morning, before_return=during_the_computation)
    resolve = _refused(morning)
    morning.cycle(REFERENCE + TICK)
    assert not pending
    if fails:
        assert (morning.job().status, morning.job().key_refused) == ("retry", True)
        resolve()
    for check in [*WINDOW[1:], *CATCH_UP]:
        morning.cycle(check + TICK)
    assert _used_newest(morning)
