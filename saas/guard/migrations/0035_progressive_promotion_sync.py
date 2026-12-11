from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("guard", "0034_wbquarantinesnapshot")]
    operations = [
        migrations.AddField(model_name="promotionsnapshot",name="refresh_requested",
            field=models.BooleanField(default=False)),
        migrations.AddField(model_name="promotionsnapshot",name="scan_state",
            field=models.JSONField(default=dict,editable=False)),
        migrations.AddField(model_name="promotionsnapshot",name="completed_at",
            field=models.DateTimeField(null=True,blank=True)),
    ]
