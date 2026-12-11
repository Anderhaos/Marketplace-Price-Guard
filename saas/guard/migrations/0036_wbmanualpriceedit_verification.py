from django.db import migrations,models


class Migration(migrations.Migration):
    dependencies=[("guard","0035_progressive_promotion_sync")]
    operations=[migrations.AddField(model_name="wbmanualpriceedit",name="verification",
        field=models.JSONField(null=True,blank=True,editable=False))]
