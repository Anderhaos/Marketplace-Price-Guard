from django.db import migrations, models
import django.db.models.deletion
import uuid


class Migration(migrations.Migration):
    dependencies = [("guard", "0046_smart_analytics")]
    operations = [
        migrations.CreateModel(
            name="SmartFulfillmentSnapshot",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("kind", models.CharField(max_length=16)),
                ("identity", models.CharField(editable=False, max_length=64)),
                ("encrypted_token", models.TextField(blank=True, editable=False)),
                ("consented_at", models.DateTimeField()),
                ("revision", models.UUIDField(default=uuid.uuid4, editable=False)),
                ("reports", models.JSONField(default=dict)),
                ("locked_until", models.DateTimeField(null=True)),
                ("next_at", models.DateTimeField(null=True)),
                ("last_error", models.CharField(blank=True, max_length=220)),
                ("account", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                    related_name="smart_fulfillment", to="guard.guardaccount")),
                ("analytics_source", models.ForeignKey(blank=True, null=True,
                    on_delete=django.db.models.deletion.CASCADE, to="guard.smartanalyticssnapshot")),
            ],
            options={"constraints": [models.UniqueConstraint(fields=("account", "kind"), name="one_fulfillment_kind")]},
        ),
    ]
