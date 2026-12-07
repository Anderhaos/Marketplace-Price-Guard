from django.db import migrations, models

class Migration(migrations.Migration):
    dependencies=[("guard","0052_manual_price_agent_origin")]
    operations=[migrations.AddField(model_name="guardaccount",name="wb_reconnecting",
                                    field=models.BooleanField(default=False,editable=False))]
