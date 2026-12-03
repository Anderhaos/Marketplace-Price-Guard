from django.db import migrations, models
from django.db.models import Q


class Migration(migrations.Migration):
    dependencies = [("push","0003_smart_consent")]
    operations = [
        migrations.AlterField(model_name="pushmessage",name="kind",
            field=models.CharField(max_length=12,choices=[("event","Event"),("digest","Digest"),("smart","Smart brief"),("budget","WB API budget")])),
        migrations.AddField(model_name="pushmessage",name="budget_key",
            field=models.CharField(max_length=100,null=True,blank=True,editable=False)),
        migrations.AddConstraint(model_name="pushmessage",
            constraint=models.UniqueConstraint(fields=("user","budget_key"),condition=Q(budget_key__isnull=False),name="push_budget_notice_once")),
    ]
