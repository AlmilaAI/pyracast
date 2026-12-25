import datetime

import django.contrib.postgres.constraints
import django.db.models.deletion
import django.db.models.expressions
import django.db.models.functions.comparison
from django.conf import settings
from django.db import migrations, models

import pyracast.outreach.models


class Migration(migrations.Migration):
    dependencies = (
        ("outreach", "0006_invoices"),
        ("plants", "0048_drop_calibration"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    )

    operations = (
        migrations.CreateModel(
            name="LastMailDay",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("day", models.DateField()),
                ("trial", models.BooleanField()),
                ("set_at", models.DateTimeField()),
                ("told_on", models.DateField(null=True)),
                (
                    "closed_as",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("moved", "Moved"),
                            ("accepted", "Accepted"),
                            ("withdrawn", "Withdrawn"),
                            ("stopped", "Stopped"),
                            ("restored", "Restored"),
                        ],
                        default="",
                        max_length=9,
                    ),
                ),
                ("closed_at", models.DateTimeField(null=True)),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, to="plants.plant"
                    ),
                ),
                (
                    "set_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "told_by",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
        ),
        migrations.RemoveConstraint(
            model_name="offer",
            name="offer_plant_excl",
        ),
        migrations.RemoveConstraint(
            model_name="offer",
            name="offer_typed_plant_excl",
        ),
        migrations.AddField(
            model_name="offer",
            name="end_asked_by",
            field=models.CharField(blank=True, db_default="", default="", max_length=200),
        ),
        migrations.AddField(
            model_name="offer",
            name="ended_on",
            field=models.DateField(null=True),
        ),
        migrations.AddConstraint(
            model_name="offer",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("end_asked_by", ""), ("ended_on__isnull", True)),
                    models.Q(
                        ("state", "accepted"),
                        ("ended_on__gte", models.F("accepted_on")),
                        ("ended_on__lte", models.F("ends_on")),
                        models.Q(("end_asked_by", ""), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="offer_ended_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="offer",
            constraint=django.contrib.postgres.constraints.ExclusionConstraint(
                condition=models.Q(
                    ("state__in", ("open", "talking", "accepted")),
                    models.Q(
                        ("ended_on__isnull", True),
                        ("ended_on__gte", models.F("starts_on")),
                        _connector="OR",
                    ),
                    ("plant__isnull", False),
                ),
                expressions=[
                    ("plant", "="),
                    (
                        pyracast.outreach.models.DaysInclusive(
                            "starts_on",
                            django.db.models.functions.comparison.Coalesce("ended_on", "ends_on"),
                        ),
                        "&&",
                    ),
                    (
                        pyracast.outreach.models.DaysInclusive(
                            "issued_on",
                            models.Case(
                                models.When(state="accepted", then=None),
                                default=django.db.models.functions.comparison.Coalesce(
                                    "extended_until", "valid_until"
                                ),
                            ),
                        ),
                        "&&",
                    ),
                ],
                name="offer_plant_excl",
            ),
        ),
        migrations.AddConstraint(
            model_name="offer",
            constraint=django.contrib.postgres.constraints.ExclusionConstraint(
                condition=models.Q(
                    ("state__in", ("open", "talking", "accepted")),
                    models.Q(
                        ("ended_on__isnull", True),
                        ("ended_on__gte", models.F("starts_on")),
                        _connector="OR",
                    ),
                    models.Q(("typed_firm_key", ""), _negated=True),
                ),
                expressions=[
                    ("typed_firm_key", "="),
                    ("plant_key", "="),
                    (
                        pyracast.outreach.models.DaysInclusive(
                            "starts_on",
                            django.db.models.functions.comparison.Coalesce("ended_on", "ends_on"),
                        ),
                        "&&",
                    ),
                    (
                        pyracast.outreach.models.DaysInclusive(
                            "issued_on",
                            models.Case(
                                models.When(state="accepted", then=None),
                                default=django.db.models.functions.comparison.Coalesce(
                                    "extended_until", "valid_until"
                                ),
                            ),
                        ),
                        "&&",
                    ),
                ],
                name="offer_typed_plant_excl",
            ),
        ),
        migrations.AddConstraint(
            model_name="lastmailday",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("closed_as__in", ["", "moved", "accepted", "withdrawn", "stopped", "restored"])
                ),
                name="lastmailday_closed_as_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="lastmailday",
            constraint=models.UniqueConstraint(
                condition=models.Q(("closed_as", "")),
                fields=("plant",),
                name="lastmailday_one_open_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="lastmailday",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("closed_as", ""), ("closed_at__isnull", True)),
                    models.Q(
                        models.Q(("closed_as", ""), _negated=True), ("closed_at__isnull", False)
                    ),
                    _connector="OR",
                ),
                name="lastmailday_closed_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="lastmailday",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("told_by__isnull", True), ("told_on__isnull", True)),
                    models.Q(
                        (
                            "day__gte",
                            django.db.models.expressions.CombinedExpression(
                                models.F("told_on"), "+", models.Value(datetime.timedelta(days=7))
                            ),
                        ),
                        ("told_by__isnull", False),
                        ("told_on__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="lastmailday_told_chk",
            ),
        ),
    )
