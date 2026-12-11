from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("billing", "0019_wb_card_refresh_policy")]
    operations = [
        migrations.CreateModel(
            name="WBRateWindow",
            fields=[
                ("key", models.CharField(max_length=64, primary_key=True, editable=False, serialize=False)),
                ("next_at", models.DateTimeField()),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={"indexes": [models.Index(fields=["next_at"], name="wb_rate_window_next")]},
        ),
    ]
