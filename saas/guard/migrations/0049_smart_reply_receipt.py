from django.db import migrations,models
import django.db.models.deletion

class Migration(migrations.Migration):
    dependencies=[("guard","0048_smart_content")]
    operations=[migrations.CreateModel(name="SmartReplyReceipt",fields=[
        ("id",models.BigAutoField(auto_created=True,primary_key=True,serialize=False,verbose_name="ID")),
        ("identity",models.CharField(max_length=64,editable=False)),
        ("target_hash",models.CharField(max_length=64,editable=False)),
        ("state",models.CharField(max_length=16,default="prepared")),
        ("checked_at",models.DateTimeField(null=True)),
        ("sent_at",models.DateTimeField(null=True)),
        ("verified_at",models.DateTimeField(null=True)),
        ("proposal",models.OneToOneField(null=True,on_delete=django.db.models.deletion.SET_NULL,
            related_name="reply_receipt",to="guard.smartactionproposal")),
    ],options={"constraints":[models.UniqueConstraint(fields=("identity","target_hash"),
        condition=models.Q(state__in=("prepared","ready","sending","submitted","unknown","moderation","confirmed","rejected")),
        name="one_reply_send_fence")]})]
