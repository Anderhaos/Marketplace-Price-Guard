from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("billing", "0023_wb_rate_observation_fence")]
    operations = [
        migrations.CreateModel(
            name="WBPackageReconciliation",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("fingerprint", models.CharField(max_length=64, unique=True, editable=False)),
                ("package", models.CharField(max_length=100)),
                ("start_date", models.DateField()),
                ("end_date", models.DateField()),
                ("provider_units", models.PositiveBigIntegerField(null=True)),
                ("provider_charge_kopecks", models.PositiveBigIntegerField(null=True)),
                ("local_summary", models.JSONField(default=dict, editable=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
        ),
    ]
