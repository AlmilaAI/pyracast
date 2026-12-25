import django.contrib.postgres.constraints
import django.db.models.deletion
import django.db.models.functions.comparison
from django.db import migrations, models

import pyracast.outreach.models


class Migration(migrations.Migration):
    dependencies = (
        ("outreach", "0004_several_firms"),
        ("plants", "0046_open_blend_v5_shared"),
    )

    operations = (
        migrations.RemoveConstraint(
            model_name="offer",
            name="offer_accepted_chk",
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
            name="confirmed_on",
            field=models.DateField(null=True),
        ),
        migrations.AddField(
            model_name="offer",
            name="extended_until",
            field=models.DateField(null=True),
        ),
        migrations.AddField(
            model_name="offer",
            name="replaces",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to="outreach.offer",
            ),
        ),
        migrations.AddConstraint(
            model_name="offer",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("extended_until__isnull", True),
                    models.Q(
                        ("extended_until__gt", models.F("valid_until")),
                        ("extended_until__lte", models.F("ends_on")),
                    ),
                    _connector="OR",
                ),
                name="offer_extended_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="offer",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("accepted_on__isnull", False),
                        ("state", "accepted"),
                        ("accepted_on__gte", models.F("issued_on")),
                        (
                            "accepted_on__lte",
                            django.db.models.functions.comparison.Coalesce(
                                "extended_until", "valid_until"
                            ),
                        ),
                        models.Q(("accepted_by", ""), _negated=True),
                        models.Q(("accepted_role", ""), _negated=True),
                        models.Q(("acceptance", ""), _negated=True),
                    ),
                    models.Q(
                        models.Q(("state", "accepted"), _negated=True),
                        ("acceptance", ""),
                        ("accepted_on__isnull", True),
                    ),
                    _connector="OR",
                ),
                name="offer_accepted_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="offer",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("confirmed_on__isnull", True),
                    models.Q(("confirmed_on__gte", models.F("accepted_on")), ("state", "accepted")),
                    _connector="OR",
                ),
                name="offer_confirmed_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="offer",
            constraint=django.contrib.postgres.constraints.ExclusionConstraint(
                condition=models.Q(
                    ("state__in", ("open", "talking", "accepted")), ("plant__isnull", False)
                ),
                expressions=[
                    ("plant", "="),
                    (pyracast.outreach.models.DaysInclusive("starts_on", "ends_on"), "&&"),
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
                    models.Q(("typed_firm_key", ""), _negated=True),
                ),
                expressions=[
                    ("typed_firm_key", "="),
                    ("plant_key", "="),
                    (pyracast.outreach.models.DaysInclusive("starts_on", "ends_on"), "&&"),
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
    )
