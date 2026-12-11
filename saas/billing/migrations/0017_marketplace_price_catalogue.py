from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("billing", "0016_ozon_guard_write_gate")]
    operations = [
        migrations.CreateModel(
            name="MarketplacePriceRevision",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("marketplace", models.CharField(default="wb", max_length=16)),
                ("effective_date", models.DateField()),
                ("source_sha256", models.CharField(max_length=64, unique=True)),
                ("rules", models.JSONField(editable=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={"ordering": ["-effective_date", "-pk"]},
        ),
        migrations.CreateModel(
            name="MarketplacePriceSelection",
            fields=[
                ("marketplace", models.CharField(max_length=16, primary_key=True, serialize=False)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("revision", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to="billing.marketplacepricerevision")),
            ],
        ),
    ]
