from django.db import migrations, models
import django.db.models.deletion
import uuid

class Migration(migrations.Migration):
    dependencies=[("guard","0047_smart_fulfillment")]
    operations=[migrations.CreateModel(name="SmartContentSnapshot",fields=[
        ("id",models.BigAutoField(auto_created=True,primary_key=True,serialize=False,verbose_name="ID")),
        ("kind",models.CharField(max_length=16)),
        ("identity",models.CharField(max_length=64,editable=False)),
        ("encrypted_token",models.TextField(editable=False)),
        ("consented_at",models.DateTimeField()),
        ("revision",models.UUIDField(default=uuid.uuid4,editable=False)),
        ("encrypted_reports",models.TextField(blank=True,editable=False)),
        ("locked_until",models.DateTimeField(null=True)),
        ("next_at",models.DateTimeField(null=True)),
        ("last_error",models.CharField(max_length=220,blank=True)),
        ("account",models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,related_name="smart_content",to="guard.guardaccount")),
    ],options={"constraints":[models.UniqueConstraint(fields=("account","kind"),name="one_smart_content_kind")]})]
