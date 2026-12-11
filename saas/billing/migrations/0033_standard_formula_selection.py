from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("billing", "0032_formula_payment_snapshot")]
    operations = [
        migrations.CreateModel(
            name="StandardFormulaSelection",
            fields=[
                ("id", models.PositiveSmallIntegerField(default=1, editable=False, primary_key=True, serialize=False)),
                ("revision", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                                               to="billing.pricingformularevision")),
            ],
            options={"constraints":[models.CheckConstraint(condition=models.Q(id=1), name="standard_formula_singleton")]},
        ),
    ]
