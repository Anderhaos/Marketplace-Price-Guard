from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("guard", "0039_smart_voice_receipts"),
        ("sessions", "0001_initial"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations = [
        migrations.CreateModel(name="OwnerMCPGrant", fields=[
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("token_digest", models.CharField(editable=False, max_length=64, unique=True)),
            ("created_at", models.DateTimeField(auto_now_add=True)),
            ("expires_at", models.DateTimeField()),
            ("revoked_at", models.DateTimeField(null=True)),
            ("calls", models.PositiveIntegerField(default=0)),
            ("owner", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL)),
            ("session", models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, to="sessions.session")),
        ]),
        migrations.CreateModel(name="OwnerMCPAudit", fields=[
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("action", models.CharField(max_length=40)),
            ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
            ("outcome", models.CharField(default="accepted", max_length=16)),
            ("grant", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to="guard.ownermcpgrant")),
        ]),
    ]
