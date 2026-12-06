from django.db import migrations,models

class Migration(migrations.Migration):
    dependencies=[("billing","0026_wb_rate_headers")]
    operations=[migrations.AddField(model_name="ownermcpsettings",name="wb_analytics_enabled",
        field=models.BooleanField(default=False,verbose_name="WB: сохранённая аналитика Smart"))]
