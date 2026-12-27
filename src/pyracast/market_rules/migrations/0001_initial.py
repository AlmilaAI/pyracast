from typing import ClassVar

import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True

    dependencies: ClassVar[list[tuple[str, str]]] = []

    operations: ClassVar[list[migrations.operations.base.Operation]] = [
        migrations.CreateModel(
            name="MarketDecision",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("first_day", models.DateField()),
                ("title", models.CharField(max_length=240)),
                ("gazette_url", models.URLField(max_length=500)),
                ("article", models.CharField(max_length=200)),
                ("is_final", models.BooleanField()),
                ("note", models.CharField(blank=True, max_length=500)),
                ("recorded_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("recorded_by", models.PositiveBigIntegerField(null=True)),
                ("source_id", models.CharField(blank=True, max_length=80)),
                ("read_on", models.DateField()),
                (
                    "undoes",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="market_rules.marketdecision",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="MarketRuleValue",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("code", models.CharField(max_length=80)),
                ("number", models.DecimalField(decimal_places=6, max_digits=14, null=True)),
                ("choice", models.CharField(max_length=20, null=True)),
                (
                    "decision",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="rates",
                        to="market_rules.marketdecision",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=("decision", "code"), name="market_rule_once"),
                    models.CheckConstraint(
                        condition=models.Q(("number", None), ("choice", None), _connector="OR"),
                        name="market_rule_one_kind",
                    ),
                ],
            },
        ),
    ]
