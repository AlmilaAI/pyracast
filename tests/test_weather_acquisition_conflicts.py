from datetime import timedelta
from typing import Any

import pytest
from django.db import DatabaseError, transaction

from pyracast.hosted_weather.contracts import evidence_values
from pyracast.hosted_weather.coordination import expire_weather_claim
from pyracast.hosted_weather.models import (
    HostedRun,
    HostedRunAvailability,
    WeatherAcquisitionConflict,
    WeatherPurchaseAttempt,
)
from pyracast.hosted_weather.settlement import settle_acquisition_attempt
from pyracast.hosted_weather.store import reconcile_pending_availability, store_series
from pyracast.openmeteo.client import OpenMeteoError
from tests.support.concurrency import behind_open_transaction
from tests.support.weather_acquisitions import AT, FIXED, LATER, NAMED, POINT, purchase, series

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize(
    "variant", ["", "latitude", "elevation", "domain", "gap", "different", "fixed"]
)
@pytest.mark.parametrize("late", [False, True])
def test_replacement_answers_preserve_every_conflicting_value(
    variant: str, late: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.hosted_weather import answers

    item = FIXED if variant == "fixed" else NAMED
    first = purchase(item, AT)
    assert expire_weather_claim(first.pk, clock=lambda: LATER)
    second = purchase(item, LATER)
    old, new = series(item, AT), series(item, LATER, "" if variant == "domain" else variant)
    if not late:
        settle_acquisition_attempt(first.token, old, clock=lambda: LATER)
    if variant == "domain":
        original = evidence_values

        def different_domain(*args: Any, **kwargs: Any) -> dict[str, object]:
            changed = original(*args, **kwargs)
            changed["domain_evidence"] = {"observed_runs": ["another"]}
            return changed

        monkeypatch.setattr(answers, "evidence_values", different_domain)
    result = settle_acquisition_attempt(second.token, new, clock=lambda: LATER)
    if late:
        if variant == "domain":
            monkeypatch.setattr(answers, "evidence_values", original)
        result = settle_acquisition_attempt(first.token, old, clock=lambda: LATER)
    assert (
        settle_acquisition_attempt(result.token, old, clock=lambda: LATER).outcome == result.outcome
    )
    expected = "admitted"
    if not variant:
        expected = "reused_equal"
    elif item == FIXED:
        expected = "fixed_conflict_retained"
    elif late:
        expected = "strict_coverage_gain" if variant == "gap" else "withheld_conflict"
    assert result.quality_decision == expected
    assert reconcile_pending_availability() == 0
    count = 2 if expected in ("admitted", "strict_coverage_gain") else 1
    assert HostedRunAvailability.objects.count() == HostedRun.objects.count() == count
    assert HostedRun.objects.latest("version").version == count
    if expected in ("fixed_conflict_retained", "withheld_conflict"):
        conflict = WeatherAcquisitionConflict.objects.get()
        assert conflict.attempt_id == result.pk
        assert result.stored_run_id is None
        assert (conflict.sha256 == HostedRun.objects.get().sha256) == (
            variant in ("latitude", "elevation", "domain")
        )
        with pytest.raises(DatabaseError), transaction.atomic():
            WeatherAcquisitionConflict.objects.update(elevation_m=2)
        with pytest.raises(DatabaseError), transaction.atomic():
            WeatherAcquisitionConflict.objects.all().delete()
    else:
        assert not WeatherAcquisitionConflict.objects.exists()
    assert result.item.last_confirmed_fetched_at == (
        AT if variant == "fixed" and not late else LATER
    )


def test_settlement_reuses_an_equal_run_committed_during_insertion() -> None:
    attempt = purchase(NAMED, AT)
    reply = series(NAMED, AT)
    stored, result = behind_open_transaction(
        lambda: store_series(NAMED, reply, POINT, clock=lambda: AT),
        lambda: settle_acquisition_attempt(attempt.token, reply, clock=lambda: LATER),
        expect_waiter="blocks",
    )
    assert stored == "stored"
    result.refresh_from_db()
    assert (result.status, result.outcome) == ("settled", "reused_equal")
    assert (
        result.stored_run_id
        == HostedRun.objects.get().pk
        == HostedRunAvailability.objects.get().run_id
    )
    assert result.item.active_claim_token is None


def test_a_late_repair_can_supersede_an_earlier_generation() -> None:
    started = NAMED.window.start + timedelta(hours=6)
    first = purchase(NAMED, started)
    settle_acquisition_attempt(first.token, series(NAMED, started, "gap"), clock=lambda: started)
    repair = purchase(NAMED, AT, version=2)
    assert expire_weather_claim(repair.pk, clock=lambda: LATER)
    replacement = purchase(NAMED, LATER, version=2)
    result = settle_acquisition_attempt(repair.token, series(NAMED, AT), clock=lambda: LATER)
    assert result.quality_decision == "admitted"
    assert result.stored_run_id == HostedRun.objects.get(version=2).pk
    assert result.item.active_claim_token == replacement.token


def test_late_absence_cannot_hide_a_replacement_or_change_its_charge() -> None:
    first = purchase(NAMED, AT)
    with pytest.raises(DatabaseError), transaction.atomic():
        WeatherPurchaseAttempt.objects.update(charge_refunded_at=AT)
    assert expire_weather_claim(first.pk, clock=lambda: LATER)
    second = purchase(NAMED, LATER)
    settle_acquisition_attempt(second.token, series(NAMED, LATER), clock=lambda: LATER)
    result = settle_acquisition_attempt(
        first.token,
        OpenMeteoError("provider_run_unavailable", retryable=False),
        clock=lambda: LATER,
    )
    assert result.item.due_at is None
    assert result.item.last_validated_generation == 2
    with pytest.raises(DatabaseError), transaction.atomic():
        WeatherPurchaseAttempt.objects.update(target_version=9)
    with pytest.raises(DatabaseError), transaction.atomic():
        WeatherPurchaseAttempt.objects.all().delete()


def test_mismatched_and_corrupt_answers_never_generate_absence() -> None:
    from pyracast.openmeteo.series import Point

    for response in (
        series(NAMED, AT, point=Point(40, 35)),
        OpenMeteoError("invalid_provider_schema", retryable=False),
    ):
        attempt = purchase(NAMED, AT)
        result = settle_acquisition_attempt(attempt.token, response, clock=lambda: LATER)
        assert result.outcome == "malformed_response"
        assert result.item.cause == "legacy_ambiguous_recheck"
    assert not HostedRun.objects.exists()


def test_incompatible_fixed_slot_cannot_be_displaced() -> None:
    from pyracast.hosted_weather.rows import row_values

    reply = series(FIXED, AT)
    attempt = purchase(FIXED, AT)
    physical = HostedRun.objects.create(**row_values(FIXED, reply), sha256="0" * 64)
    result = settle_acquisition_attempt(attempt.token, reply, clock=lambda: LATER)
    assert result.outcome == "slot_blocked"
    assert HostedRun.objects.get() == physical
    assert not WeatherAcquisitionConflict.objects.exists()


def test_an_invalid_grid_never_proves_usable_coverage() -> None:
    from dataclasses import replace

    from pyracast.hosted_weather.coordination import arm_attempt

    invalid = series(NAMED, AT)
    invalid = replace(invalid, cell=replace(invalid.cell, latitude=91))
    attempt = purchase(NAMED, AT)
    assert not arm_attempt(attempt, AT, receipt=attempt.weatherreceipt, allowed=True)
    assert not expire_weather_claim(attempt.pk, clock=lambda: AT)
    result = settle_acquisition_attempt(attempt.token, invalid, clock=lambda: LATER)
    assert result.outcome == "stored_unusable"
    assert result.item.cause == "mature_unusable_stored"


def test_late_unusable_data_cannot_override_a_newer_negative() -> None:
    first = purchase(NAMED, AT)
    assert expire_weather_claim(first.pk, clock=lambda: LATER)
    second = purchase(NAMED, LATER)
    confirmed = settle_acquisition_attempt(
        second.token, OpenMeteoError("provider_run_empty", retryable=False), clock=lambda: LATER
    )
    result = settle_acquisition_attempt(
        first.token, series(NAMED, AT, "unusable"), clock=lambda: LATER
    )
    assert result.item.last_confirmed_fetched_at == AT
    assert result.item.due_at == confirmed.item.due_at
    assert result.item.cause == "mature_confirmed_absence"
    assert result.item.last_validated_generation == second.generation


def test_an_unsupported_repair_preserves_the_last_usable_observation() -> None:
    started = NAMED.window.start + timedelta(hours=6)
    first = purchase(NAMED, started)
    settle_acquisition_attempt(first.token, series(NAMED, started, "gap"), clock=lambda: started)
    repair = purchase(NAMED, AT, version=2)
    result = settle_acquisition_attempt(
        repair.token,
        OpenMeteoError("provider_refused", retryable=False, status_code=400),
        clock=lambda: AT,
    )
    assert result.outcome == "unsupported_request"
    assert result.item.last_validated_outcome == "stored_usable"
    assert result.item.last_validated_generation == first.generation
    assert result.item.recovery_observed_at is None
