from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("guard", "0036_wbmanualpriceedit_verification")]
    operations = [
        migrations.CreateModel(
            name="SmartActionConsent",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("enabled", models.BooleanField(default=False)),
                ("revision", models.UUIDField(editable=False)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("account", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name="smart_action_consent", to="guard.guardaccount")),
            ],
        ),
        migrations.CreateModel(
            name="SmartActionProposal",
            fields=[
                ("id", models.UUIDField(editable=False, primary_key=True, serialize=False)),
                ("request_id", models.UUIDField(editable=False)),
                ("action", models.CharField(max_length=32)),
                ("arguments", models.JSONField()),
                ("rows", models.JSONField()),
                ("preview_token", models.TextField(blank=True, editable=False)),
                ("consent_revision", models.UUIDField(editable=False)),
                ("policy_revision", models.DateTimeField(editable=False)),
                ("observed_at", models.DateTimeField()),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("expires_at", models.DateTimeField()),
                ("approved_at", models.DateTimeField(null=True)),
                ("cancelled_at", models.DateTimeField(null=True)),
                ("account", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="smart_action_proposals", to="guard.guardaccount")),
            ],
        ),
        migrations.AddConstraint(model_name="smartactionproposal", constraint=models.UniqueConstraint(fields=("account", "request_id"), name="one_smart_action_request_per_store")),
    ]
