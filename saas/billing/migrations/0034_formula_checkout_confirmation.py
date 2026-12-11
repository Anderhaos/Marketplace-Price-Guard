from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("billing", "0033_standard_formula_selection")]
    operations = [
        migrations.CreateModel(
            name="FormulaCheckoutConfirmation",
            fields=[
                ("id", models.UUIDField(editable=False, primary_key=True, serialize=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("payment", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                    related_name="formula_confirmations", to="billing.subscriptionpayment")),
            ],
        ),
    ]
