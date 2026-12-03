from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("guard", "0026_legal_acceptance")]
    operations = [
        migrations.AddField(model_name="guardaccount", name="wb_cards_refreshed_at",
                            field=models.DateTimeField(null=True, blank=True, editable=False)),
        migrations.AddField(model_name="guardaccount", name="wb_cards_retry_at",
                            field=models.DateTimeField(null=True, blank=True, editable=False)),
    ]
