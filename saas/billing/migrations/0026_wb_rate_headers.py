from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("billing", "0025_api_budget_store_identity")]
    operations = [
        migrations.AddField(model_name="marketplaceapiattempt", name="wb_rate_headers",
            field=models.JSONField(default=dict, null=True, blank=True, editable=False)),
    ]
