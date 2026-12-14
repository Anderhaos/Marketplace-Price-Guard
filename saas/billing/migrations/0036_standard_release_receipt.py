from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("billing", "0035_wb_opening_exposure"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations = [
        migrations.CreateModel(
            name="StandardReleaseReceipt",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("criterion", models.CharField(max_length=32)),
                ("verdict", models.CharField(max_length=12, choices=[
                    ("accepted", "Подтверждено владельцем"), ("withdrawn", "Отозвано")])),
                ("observed_on", models.DateField()),
                ("source", models.URLField(max_length=240)),
                ("scope", models.JSONField(default=dict, editable=False)),
                ("recorded_by", models.ForeignKey(to=settings.AUTH_USER_MODEL,
                    on_delete=django.db.models.deletion.PROTECT, editable=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={"ordering": ["-pk"], "verbose_name": "Доказательство приёмки Standard",
                "verbose_name_plural": "Доказательства приёмки Standard"},
        ),
    ]
