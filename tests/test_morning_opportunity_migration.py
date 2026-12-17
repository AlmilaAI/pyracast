import pytest
from django.db import transaction

from pyracast.hosted_weather.models import MorningOpportunity, WeatherFeed
from pyracast.method_forecasts.weather_feeds import ensure_weather_feed
from tests.support.migrations import forward, migrate_schema
from tests.support.morning import REFERENCE


@pytest.mark.django_db(transaction=True)
def test_opening_the_morning_table_leaves_existing_feeds_unchanged() -> None:
    migrate_schema(("hosted_weather", "0015_weather_withdrawals"))
    with transaction.atomic():
        ensure_weather_feed(39, 35, "Europe/Istanbul", REFERENCE)
    feeds = list(WeatherFeed.objects.values())
    forward()
    assert list(WeatherFeed.objects.values()) == feeds
    assert not MorningOpportunity.objects.exists()
