from django.db import migrations,models
import django.db.models.deletion
import uuid

class Migration(migrations.Migration):
    dependencies=[("guard","0045_smart_ad_pause")]
    operations=[migrations.CreateModel(name="SmartAnalyticsSnapshot",fields=[
        ("id",models.BigAutoField(auto_created=True,primary_key=True,serialize=False,verbose_name="ID")),
        ("identity",models.CharField(max_length=64,editable=False)),
        ("encrypted_token",models.TextField(editable=False)),
        ("consented_at",models.DateTimeField()),
        ("revision",models.UUIDField(default=uuid.uuid4,editable=False)),
        ("cohort",models.JSONField(default=list)),
        ("rows",models.JSONField(default=list)),
        ("period",models.JSONField(default=dict)),
        ("offset",models.PositiveIntegerField(default=0)),
        ("truncated",models.BooleanField(default=False)),
        ("complete",models.BooleanField(default=False)),
        ("fetched_at",models.DateTimeField(null=True)),
        ("search",models.JSONField(default=dict)),
        ("history",models.JSONField(default=dict)),
        ("locked_until",models.DateTimeField(null=True)),
        ("next_at",models.DateTimeField(null=True)),
        ("last_error",models.CharField(max_length=220,blank=True)),
        ("account",models.OneToOneField(on_delete=django.db.models.deletion.CASCADE,related_name="smart_analytics",to="guard.guardaccount")),
    ])]
