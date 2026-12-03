from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("billing", "0020_wb_rate_window")]
    operations = [
        migrations.AddField(model_name="marketplaceapiattempt", name="budget_exposure_kopecks",
                            field=models.PositiveBigIntegerField(null=True)),
        migrations.CreateModel(
            name="OwnerTariffLimitRevision",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("max_stores", models.PositiveIntegerField(null=True)),
                ("max_products", models.PositiveIntegerField(null=True)),
                ("min_price_minutes", models.PositiveIntegerField(null=True)),
                ("min_promotion_minutes", models.PositiveIntegerField(null=True)),
                ("monthly_api_kopecks", models.PositiveBigIntegerField(null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("offer", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                    related_name="limit_revisions", to="billing.ownertariffoffer")),
            ],
        ),
        migrations.CreateModel(
            name="OwnerTariffLimitSelection",
            fields=[
                ("offer", models.OneToOneField(on_delete=django.db.models.deletion.PROTECT,
                    primary_key=True, serialize=False, to="billing.ownertariffoffer")),
                ("revision", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                    to="billing.ownertarifflimitrevision")),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
        ),
        migrations.CreateModel(
            name="OwnerAPIBudgetPolicy",
            fields=[
                ("id", models.PositiveSmallIntegerField(editable=False, primary_key=True, serialize=False)),
                ("enabled", models.BooleanField(default=False)),
                ("emergency_stop", models.BooleanField(default=False)),
                ("service_kopecks", models.PositiveBigIntegerField(null=True)),
                ("customer_kopecks", models.PositiveBigIntegerField(null=True)),
                ("store_kopecks", models.PositiveBigIntegerField(null=True)),
                ("warning_percent", models.PositiveSmallIntegerField(default=80)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
        ),
    ]
