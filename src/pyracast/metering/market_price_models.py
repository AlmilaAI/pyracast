from django.db import models
from django.db.models import Q
from django.utils import timezone

from pyracast.db import choices_check


class PriceSeries(models.TextChoices):
    DAY_AHEAD = "day_ahead", "Day-ahead price"


class MarketPriceFeed(models.Model):
    series = models.CharField(max_length=16, choices=PriceSeries)
    available_at = models.DateTimeField()
    # Empty while the last read failed.
    answered_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = (
            choices_check("series", PriceSeries),
            models.UniqueConstraint(fields=("series",), name="marketpricefeed_series_uniq"),
        )


class MarketPrice(models.Model):
    """One hour's price in TL/MWh. A correction adds a row under the day's next publication."""

    series = models.CharField(max_length=16, choices=PriceSeries)
    starts_at = models.DateTimeField()
    publication = models.PositiveSmallIntegerField()
    price = models.DecimalField(max_digits=12, decimal_places=6)
    first_seen_at = models.DateTimeField()

    class Meta:
        constraints = (
            choices_check("series", PriceSeries),
            models.UniqueConstraint(
                fields=("series", "starts_at", "publication"), name="marketprice_publication_uniq"
            ),
            models.CheckConstraint(
                condition=Q(publication__gte=1), name="marketprice_publication_chk"
            ),
        )
