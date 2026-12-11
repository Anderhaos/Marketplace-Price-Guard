from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("billing", "0031_pricing_formula_revision")]
    operations = [
        migrations.CreateModel(
            name="FormulaPaymentSnapshot",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("payload", models.JSONField(editable=False)),
                ("fingerprint", models.CharField(editable=False, max_length=64)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("payment", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE,
                    related_name="formula_snapshot", to="billing.subscriptionpayment")),
                ("policy", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                    to="billing.pricingformularevision")),
                ("provider_revision", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                    to="billing.marketplacepricerevision")),
            ],
        ),
    ]
