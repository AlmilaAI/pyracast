from datetime import UTC, date, datetime, time
from unittest import mock

from django.apps import apps
from django.core.checks import Tags, run_checks


# Django calls a fixed time default suspicious while the clock is within ten seconds of it.
def test_model_checks_are_silent_at_the_default_send_time() -> None:
    with mock.patch(
        "django.utils.timezone.now", return_value=datetime(2026, 12, 25, 9, tzinfo=UTC)
    ):
        assert run_checks(tags=[Tags.models]) == []


def test_no_model_field_has_a_fixed_date_or_time_default() -> None:
    fixed = [
        str(field)
        for model in apps.get_models()
        for field in model._meta.local_fields
        if field.has_default() and isinstance(field.default, date | time)
    ]
    assert fixed == []
