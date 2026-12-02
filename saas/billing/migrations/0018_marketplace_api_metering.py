from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("billing", "0017_marketplace_price_catalogue")]
    operations = [
        migrations.CreateModel(
            name="MarketplaceAPIAttempt",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("request_id", models.UUIDField()),
                ("started_at", models.DateTimeField(db_index=True)),
                ("finished_at", models.DateTimeField(null=True)),
                ("marketplace", models.CharField(max_length=16)),
                ("method", models.CharField(max_length=8)),
                ("endpoint", models.CharField(max_length=180)),
                ("customer_id", models.PositiveBigIntegerField(null=True)),
                ("store_id", models.PositiveBigIntegerField(null=True)),
                ("classification", models.CharField(max_length=8, default="unknown")),
                ("revision_id", models.PositiveBigIntegerField(null=True)),
                ("package", models.CharField(max_length=100, blank=True)),
                ("package_size", models.PositiveIntegerField(null=True)),
                ("package_price_kopecks", models.PositiveIntegerField(null=True)),
                ("units", models.PositiveBigIntegerField(null=True)),
                ("signed", models.BooleanField(default=False)),
                ("status", models.PositiveSmallIntegerField(null=True)),
                ("outcome", models.CharField(max_length=24, default="pending")),
                ("latency_ms", models.PositiveIntegerField(null=True)),
            ],
            options={"indexes": [models.Index(fields=["marketplace", "started_at"], name="api_attempt_market_time")]},
        ),
        migrations.CreateModel(
            name="OwnerWBServiceSecret",
            fields=[
                ("id", models.PositiveSmallIntegerField(primary_key=True, editable=False, serialize=False)),
                ("encrypted_secret", models.TextField(blank=True, editable=False)),
                ("enabled", models.BooleanField(default=False)),
                ("service_asid", models.CharField(max_length=64, blank=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
        ),
    ]
