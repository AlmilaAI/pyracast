from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = (("links", "0002_workspace_connections"),)

    operations = (
        migrations.CreateModel(
            name="InstallerLink",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("account_id", models.BigIntegerField(unique=True)),
                ("membership_id", models.BigIntegerField()),
                ("issued_revision", models.PositiveIntegerField()),
                ("revision", models.PositiveIntegerField()),
                ("digest", models.CharField(max_length=64, unique=True)),
                ("expires_at", models.DateTimeField(db_index=True)),
                ("submitted_at", models.DateTimeField(null=True)),
                ("site_id", models.BigIntegerField(null=True)),
                ("inspection_since", models.DateTimeField(null=True)),
                ("notified_at", models.DateTimeField(null=True)),
            ],
        ),
    )
