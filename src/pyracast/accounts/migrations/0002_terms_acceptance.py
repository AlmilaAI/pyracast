import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = (
        ("accounts", "0001_initial"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    )

    operations = (
        migrations.CreateModel(
            name="TermsAcceptance",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("version", models.DateField()),
                ("accepted_at", models.DateTimeField()),
                (
                    "way",
                    models.CharField(
                        choices=[("signup", "Sign-up"), ("notice", "Notice")], max_length=6
                    ),
                ),
                (
                    "account",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("account", "version"), name="termsacceptance_account_version_uniq"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("way__in", ["signup", "notice"])),
                        name="termsacceptance_way_chk",
                    ),
                ],
            },
        ),
    )
