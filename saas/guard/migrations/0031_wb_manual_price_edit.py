from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("guard", "0030_wb_card_scan")]
    operations = [
        migrations.AddField(model_name="upload", name="manual_price_edit",
                            field=models.BooleanField(default=False, null=True, editable=False)),
        migrations.CreateModel(name="WBManualPriceEdit", fields=[
            ("id", models.UUIDField(primary_key=True, editable=False, serialize=False)),
            ("state", models.CharField(max_length=16, default="queued")),
            ("rows", models.JSONField(default=list)),
            ("results", models.JSONField(default=list)),
            ("rules_version", models.PositiveIntegerField()),
            ("credential_digest", models.CharField(max_length=64, editable=False)),
            ("created_at", models.DateTimeField(auto_now_add=True)),
            ("updated_at", models.DateTimeField(auto_now=True)),
            ("expires_at", models.DateTimeField()),
            ("observed_at", models.DateTimeField(null=True)),
            ("send_id", models.UUIDField(null=True, unique=True, editable=False)),
            ("upload_id", models.PositiveBigIntegerField(null=True)),
            ("message", models.CharField(max_length=240, blank=True)),
            ("account", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                related_name="manual_price_edits", to="guard.guardaccount")),
        ], options={"constraints": [models.UniqueConstraint(fields=("account",),
            condition=models.Q(state__in=("queued", "ready", "sending", "submitted")), name="one_active_wb_manual_edit")]}),
    ]
