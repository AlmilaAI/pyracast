import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = (
        ("accounts", "0005_workspace_deletion"),
        ("links", "0001_initial"),
    )

    operations = (
        migrations.AddField(
            model_name="sourceaccount",
            name="accepted_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="sourceaccount",
            name="deadline",
            field=models.DateField(null=True),
        ),
        migrations.AddField(
            model_name="sourceaccount",
            name="discard_at",
            field=models.DateTimeField(db_index=True, null=True),
        ),
        migrations.AddField(
            model_name="sourceaccount",
            name="discovery",
            field=models.BinaryField(default=bytes),
        ),
        migrations.AddField(
            model_name="sourceaccount",
            name="failure",
            field=models.CharField(blank=True, max_length=32),
        ),
        migrations.AddField(
            model_name="sourceaccount",
            name="lost_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="sourceaccount",
            name="page",
            field=models.PositiveIntegerField(default=1),
        ),
        migrations.AddField(
            model_name="sourceaccount",
            name="phase",
            field=models.CharField(default="active", max_length=16),
        ),
        migrations.AddField(
            model_name="sourceaccount",
            name="revision",
            field=models.PositiveIntegerField(default=1),
        ),
        migrations.AddField(
            model_name="sourceaccount",
            name="step",
            field=models.PositiveSmallIntegerField(default=1),
        ),
        migrations.AddField(
            model_name="sourceaccount",
            name="workspace",
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.CASCADE, to="accounts.tenant"
            ),
        ),
        migrations.AddField(
            model_name="sourcegrant",
            name="denied_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="sourcegrant",
            name="last_data_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="sourcegrant",
            name="last_poll_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="sourcegrant",
            name="missed_since",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="sourcegrant",
            name="repaired_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="sourcegrant",
            name="station_name",
            field=models.CharField(blank=True, max_length=256),
        ),
    )
