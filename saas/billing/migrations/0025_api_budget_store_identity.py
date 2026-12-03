from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("billing", "0024_wb_package_reconciliation")]
    operations = [
        migrations.AddField(model_name="marketplaceapiattempt", name="provider_store_key",
            field=models.CharField(max_length=64, blank=True, default="", editable=False)),
        migrations.AddIndex(model_name="marketplaceapiattempt",
            index=models.Index(fields=["marketplace","provider_store_key","started_at"],
                               name="api_attempt_store_time")),
    ]
