from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("billing", "0021_tariff_limits_and_api_budget")]
    operations = [
        migrations.CreateModel(
            name="WBWriteJournal",
            fields=[
                ("key", models.CharField(max_length=64, primary_key=True, serialize=False, editable=False)),
                ("operation", models.UUIDField(unique=True, editable=False)),
                ("customer_id", models.PositiveBigIntegerField()),
                ("store_id", models.PositiveBigIntegerField()),
                ("changes", models.JSONField(default=list)),
                ("upload_id", models.PositiveBigIntegerField(null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
        ),
    ]
