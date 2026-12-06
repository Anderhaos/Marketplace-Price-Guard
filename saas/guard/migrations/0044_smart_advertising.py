from django.db import migrations,models
import django.db.models.deletion
import uuid

class Migration(migrations.Migration):
    dependencies=[("guard","0043_finance_period")]
    operations=[migrations.CreateModel(name="SmartAdvertisingSnapshot",fields=[
        ("id",models.BigAutoField(auto_created=True,primary_key=True,serialize=False,verbose_name="ID")),
        ("identity",models.CharField(editable=False,max_length=64)),
        ("encrypted_token",models.TextField(editable=False)),
        ("consented_at",models.DateTimeField()),
        ("revision",models.UUIDField(default=uuid.uuid4,editable=False)),
        ("campaigns",models.JSONField(default=list)),
        ("cursor",models.CharField(blank=True,editable=False,max_length=2048)),
        ("cursor_hashes",models.JSONField(default=list,editable=False)),
        ("complete",models.BooleanField(default=False)),
        ("fetched_at",models.DateTimeField(blank=True,null=True)),
        ("stats",models.JSONField(default=dict)),
        ("budget",models.JSONField(default=dict)),
        ("locked_until",models.DateTimeField(blank=True,null=True)),
        ("next_at",models.DateTimeField(blank=True,null=True)),
        ("last_error",models.CharField(blank=True,max_length=220)),
        ("account",models.OneToOneField(on_delete=django.db.models.deletion.CASCADE,related_name="smart_advertising",to="guard.guardaccount")),
    ])]
