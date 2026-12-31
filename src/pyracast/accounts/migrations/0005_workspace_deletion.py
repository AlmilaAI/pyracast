from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = (("accounts", "0004_portfolio_feed_token"),)

    operations = (
        migrations.AddField(
            model_name="tenant", name="deleted_at", field=models.DateTimeField(null=True)
        ),
        migrations.AddField(
            model_name="tenant", name="purge_not_before", field=models.DateTimeField(null=True)
        ),
        migrations.AddField(
            model_name="tenant", name="purge_started_at", field=models.DateTimeField(null=True)
        ),
        migrations.AddConstraint(
            model_name="tenant",
            constraint=models.CheckConstraint(
                condition=models.Q(deleted_at__isnull=False)
                | models.Q(purge_not_before__isnull=True, purge_started_at__isnull=True),
                name="tenant_purge_deleted_chk",
            ),
        ),
    )
