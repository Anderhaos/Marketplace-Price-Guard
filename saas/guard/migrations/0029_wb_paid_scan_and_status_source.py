from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("guard", "0028_wb_inventory_scan")]
    operations = [
        migrations.AddField(model_name="upload", name="wb_status_source",
                            field=models.CharField(default="history", editable=False, max_length=8)),
        migrations.AddField(model_name="wbinventoryscan", name="manual_repeat",
                            field=models.BooleanField(default=False)),
    ]
