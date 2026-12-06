from django.db import migrations,models
import django.db.models.deletion

class Migration(migrations.Migration):
    dependencies=[("guard","0049_smart_reply_receipt")]
    operations=[migrations.CreateModel(name="SmartCardEditReceipt",fields=[
        ("id",models.BigAutoField(auto_created=True,primary_key=True,serialize=False,verbose_name="ID")),
        ("identity",models.CharField(max_length=64,editable=False)),
        ("nm_id",models.PositiveBigIntegerField()),
        ("state",models.CharField(max_length=16,default="prepared")),
        ("encrypted_plan",models.TextField(blank=True,editable=False)),
        ("plan_digest",models.CharField(max_length=64,blank=True,editable=False)),
        ("checked_at",models.DateTimeField(null=True)),
        ("sent_at",models.DateTimeField(null=True)),
        ("verified_at",models.DateTimeField(null=True)),
        ("error_count",models.PositiveIntegerField(default=0)),
        ("proposal",models.OneToOneField(null=True,on_delete=django.db.models.deletion.SET_NULL,
            related_name="card_edit_receipt",to="guard.smartactionproposal")),
    ],options={"constraints":[models.UniqueConstraint(fields=("identity","nm_id"),
        condition=models.Q(state__in=("prepared","ready","sending","submitted","unknown")),
        name="one_active_smart_card_edit")]})]
