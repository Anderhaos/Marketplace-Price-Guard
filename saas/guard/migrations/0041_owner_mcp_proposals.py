from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("guard", "0040_owner_mcp_grants")]
    operations = [
        migrations.AddField(model_name="ownermcpgrant", name="allow_proposals", field=models.BooleanField(default=False)),
        migrations.CreateModel(name="OwnerMCPProposal", fields=[
            ("id", models.UUIDField(editable=False, primary_key=True, serialize=False)),
            ("request_id", models.UUIDField(editable=False)),
            ("setting", models.CharField(max_length=32)),
            ("before", models.BooleanField()),
            ("after", models.BooleanField()),
            ("policy_revision", models.DateTimeField()),
            ("created_at", models.DateTimeField(auto_now_add=True)),
            ("expires_at", models.DateTimeField()),
            ("status", models.CharField(default="pending", max_length=12)),
            ("resolved_at", models.DateTimeField(null=True)),
            ("grant", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to="guard.ownermcpgrant")),
        ]),
        migrations.AddConstraint(model_name="ownermcpproposal",
            constraint=models.UniqueConstraint(fields=("grant","request_id"), name="one_owner_mcp_request_per_grant")),
    ]
