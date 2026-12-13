from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("billing", "0034_formula_checkout_confirmation")]
    operations = [
        migrations.CreateModel(
            name="WBOpeningExposure",
            fields=[
                ("receipt", models.OneToOneField(primary_key=True, serialize=False,
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name="opening_exposure", to="billing.marketplaceapiattempt")),
                ("amount_kopecks", models.PositiveBigIntegerField()),
                ("evidence_sha256", models.CharField(max_length=64, editable=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
        ),
    ]
