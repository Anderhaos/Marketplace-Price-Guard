from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("billing", "0030_attempt_entity_bound")]
    operations = [
        migrations.CreateModel(
            name="PricingFormulaRevision",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("base_kopecks", models.PositiveIntegerField()),
                ("plan_coefficients", models.JSONField()),
                ("scale_bands", models.JSONField()),
                ("expense_markup_bps", models.PositiveIntegerField()),
                ("tolerance_percent", models.PositiveSmallIntegerField()),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={
                "ordering": ["-pk"],
                "verbose_name": "Версия формулы цены",
                "verbose_name_plural": "Конфигуратор цены (черновики)",
            },
        ),
    ]
