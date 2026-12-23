from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = (("metering", "0028_market_prices"),)

    operations = (
        migrations.AddField(
            model_name="marketpricefeed",
            name="answered_at",
            field=models.DateTimeField(null=True),
        ),
    )
