from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("billing", "0022_wb_write_journal")]
    operations = [
        migrations.AddField(model_name="wbratewindow", name="pending_request",
                            field=models.UUIDField(null=True, editable=False, db_index=True)),
        migrations.AddField(model_name="wbratewindow", name="pending_since",
                            field=models.DateTimeField(null=True, editable=False)),
        migrations.AddField(model_name="wbratewindow", name="pending_customer_id",
                            field=models.PositiveBigIntegerField(null=True, editable=False)),
        migrations.AddField(model_name="wbratewindow", name="pending_store_id",
                            field=models.PositiveBigIntegerField(null=True, editable=False)),
    ]
