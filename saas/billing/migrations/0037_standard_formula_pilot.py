from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("billing", "0036_standard_release_receipt")]
    operations = [
        migrations.AddField(model_name="standardformulaselection", name="pilot_user_ids",
                            field=models.JSONField(default=list)),
        migrations.AddField(model_name="standardformulaselection", name="public",
                            field=models.BooleanField(default=False)),
        migrations.AddField(model_name="standardformulaselection", name="approval_source",
                            field=models.URLField(blank=True, max_length=240)),
    ]
