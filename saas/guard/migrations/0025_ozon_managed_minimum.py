from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("guard", "0024_store_identity")]
    operations = [
        migrations.AddField(model_name="ozonproduct", name="managed_min_price",
            field=models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)),
        migrations.AddField(model_name="ozonproduct", name="managed_min_baseline",
            field=models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)),
        migrations.AddField(model_name="ozonproduct", name="managed_min_currency",
            field=models.CharField(max_length=3, blank=True, default=""), preserve_default=False),
    ]
