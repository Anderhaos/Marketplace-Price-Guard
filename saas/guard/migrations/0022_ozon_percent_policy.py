from django.core.validators import MaxValueValidator
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("guard", "0021_ozonproduct")]
    operations = [
        migrations.AddField(model_name="guardaccount", name="ozon_write_capable",
            field=models.BooleanField(default=False)),
        migrations.AddField(model_name="ozonproduct", name="guard_checked_at",
            field=models.DateTimeField(null=True, blank=True)),
        migrations.AddField(model_name="ozonproduct", name="guard_verified_until",
            field=models.DateTimeField(null=True, blank=True)),
        migrations.AddField(model_name="ozonproduct", name="guard_issue",
            field=models.CharField(max_length=240, blank=True, default=""), preserve_default=False),
        migrations.AddField(model_name="ozonproduct", name="reference_price",
            field=models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)),
        migrations.AddField(model_name="ozonproduct", name="reference_currency",
            field=models.CharField(max_length=3, blank=True, default=""), preserve_default=False),
        migrations.AddField(model_name="ozonproduct", name="allowed_discount_override",
            field=models.PositiveSmallIntegerField(null=True, blank=True, validators=[MaxValueValidator(99)])),
    ]
