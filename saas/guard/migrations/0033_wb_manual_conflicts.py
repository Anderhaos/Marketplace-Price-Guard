from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("guard", "0032_wb_price_floor")]
    operations = [
        migrations.AddField(model_name="wbmanualpriceedit",name="conflicts",
                            field=models.JSONField(null=True,blank=True,editable=False)),
        migrations.RemoveConstraint(model_name="wbmanualpriceedit",name="one_active_wb_manual_edit"),
        migrations.AddConstraint(model_name="wbmanualpriceedit",constraint=models.UniqueConstraint(
            fields=("account",),condition=models.Q(state__in=("queued","ready","sending","submitted","conflict")),
            name="one_active_wb_manual_edit")),
    ]
