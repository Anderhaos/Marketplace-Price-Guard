from django.db import migrations, models

class Migration(migrations.Migration):
    dependencies = [("billing", "0029_standard_tiers")]
    operations = [
        migrations.AddField(model_name="marketplaceapiattempt", name="estimated_max_units",
            field=models.PositiveBigIntegerField(null=True, editable=False)),
    ]
