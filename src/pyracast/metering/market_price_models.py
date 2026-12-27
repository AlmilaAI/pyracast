from django.db import models
from django.db.models import Q
from django.utils import timezone

from pyracast.db import choices_check


class PriceSeries(models.TextChoices):
    DAY_AHEAD = "day_ahead", "Day-ahead price"
    SYSTEM_MARGINAL = "system_marginal", "System marginal price"


class BalanceDirection(models.TextChoices):
    SHORT = "short", "Short"
    SURPLUS = "surplus", "Surplus"
    BALANCED = "balanced", "Balanced"


class MarketPriceFeed(models.Model):
    series = models.CharField(max_length=16, choices=PriceSeries)
    available_at = models.DateTimeField()
    # Empty while the last read failed.
    answered_at = models.DateTimeField(null=True)
    # First day of the newest month read after its final settlement; only system marginal has one.
    settled_month = models.DateField(null=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = (
            choices_check("series", PriceSeries),
            models.UniqueConstraint(fields=("series",), name="marketpricefeed_series_uniq"),
            models.CheckConstraint(
                condition=Q(settled_month__isnull=True)
                | Q(series=PriceSeries.SYSTEM_MARGINAL, settled_month__day=1),
                name="marketpricefeed_settled_month_chk",
            ),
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


class SystemDirection(models.Model):
    """One hour's balancing system direction. A correction adds a row under the next publication."""

    starts_at = models.DateTimeField()
    publication = models.PositiveSmallIntegerField()
    direction = models.CharField(max_length=12, choices=BalanceDirection)
    first_seen_at = models.DateTimeField()

    class Meta:
        constraints = (
            choices_check("direction", BalanceDirection),
            models.UniqueConstraint(
                fields=("starts_at", "publication"), name="systemdirection_publication_uniq"
            ),
            models.CheckConstraint(
                condition=Q(publication__gte=1), name="systemdirection_publication_chk"
            ),
        )
