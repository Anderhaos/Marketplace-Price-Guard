from django.db import migrations,models
import django.db.models.deletion

class Migration(migrations.Migration):
    dependencies=[("guard","0044_smart_advertising")]
    operations=[migrations.CreateModel(name="SmartAdPauseReceipt",fields=[
        ("id",models.BigAutoField(auto_created=True,primary_key=True,serialize=False,verbose_name="ID")),
        ("identity",models.CharField(max_length=64,editable=False)),
        ("campaign",models.PositiveBigIntegerField()),
        ("state",models.CharField(default="prepared",max_length=16)),
        ("checked_at",models.DateTimeField(null=True)),
        ("sent_at",models.DateTimeField(null=True)),
        ("verified_at",models.DateTimeField(null=True)),
        ("message",models.CharField(blank=True,max_length=220)),
        ("proposal",models.OneToOneField(on_delete=django.db.models.deletion.SET_NULL,null=True,related_name="ad_pause",to="guard.smartactionproposal")),
    ],options={"constraints":[models.UniqueConstraint(fields=("identity","campaign"),
        condition=models.Q(state__in=("prepared","ready","sending","submitted","unknown")),name="one_unresolved_ad_pause")]})]
