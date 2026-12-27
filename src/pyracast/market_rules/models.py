from django.db import models
from django.utils import timezone


class MarketDecision(models.Model):
    first_day = models.DateField()
    title = models.CharField(max_length=240)
    gazette_url = models.URLField(max_length=500)
    article = models.CharField(max_length=200)
    is_final = models.BooleanField()
    note = models.CharField(max_length=500, blank=True)
    recorded_at = models.DateTimeField(default=timezone.now)
    recorded_by = models.PositiveBigIntegerField(null=True)
    undoes = models.ForeignKey("self", null=True, on_delete=models.PROTECT)
    source_id = models.CharField(max_length=80, blank=True)
    read_on = models.DateField()


class MarketRuleValue(models.Model):
    decision = models.ForeignKey(MarketDecision, on_delete=models.PROTECT, related_name="rates")
    code = models.CharField(max_length=80)
    number = models.DecimalField(max_digits=14, decimal_places=6, null=True)
    choice = models.CharField(max_length=20, null=True)

    class Meta:
        constraints = (
            models.UniqueConstraint(fields=("decision", "code"), name="market_rule_once"),
            models.CheckConstraint(
                condition=models.Q(number=None) | models.Q(choice=None), name="market_rule_one_kind"
            ),
        )
