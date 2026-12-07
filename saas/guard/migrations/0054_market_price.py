from django.db import migrations, models
import django.db.models.deletion
import django.core.validators
import django.utils.timezone

class Migration(migrations.Migration):
    dependencies = [("guard", "0053_wb_reconnecting")]
    operations = [
        migrations.CreateModel(name="MarketPriceSettings", fields=[
            ("id", models.PositiveSmallIntegerField(default=1, editable=False, primary_key=True, serialize=False)),
            ("enabled", models.BooleanField(default=False)), ("licence_confirmed", models.BooleanField(default=False)),
            ("encrypted_key", models.TextField(blank=True, editable=False)),
            ("daily_limit", models.PositiveIntegerField(default=100, validators=[django.core.validators.MinValueValidator(1), django.core.validators.MaxValueValidator(2880)])),
            ("next_request_at", models.DateTimeField(blank=True, editable=False, null=True)),
            ("quota_day", models.DateField(blank=True, editable=False, null=True)),
            ("quota_used", models.PositiveIntegerField(default=0, editable=False)),
            ("last_status", models.CharField(blank=True, editable=False, max_length=32)),
            ("updated_at", models.DateTimeField(auto_now=True)),
        ]),
        migrations.CreateModel(name="MarketPriceQuery", fields=[
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("query", models.CharField(max_length=200, unique=True)),
            ("rows", models.JSONField(blank=True, default=list, editable=False)),
            ("observed_at", models.DateTimeField(blank=True, null=True)),
            ("due_at", models.DateTimeField(db_index=True, default=django.utils.timezone.now)),
            ("status", models.CharField(default="queued", max_length=32)),
        ]),
        migrations.CreateModel(name="MarketPriceWatch", fields=[
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("requested_at", models.DateTimeField(default=django.utils.timezone.now)),
            ("product", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, to="guard.product")),
            ("search", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="watches", to="guard.marketpricequery")),
        ]),
    ]
