from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("guard", "0038_smart_chat_receipts")]
    operations = [
        migrations.AlterField(model_name="assistantairequest", name="source",
            field=models.CharField(max_length=12, default="manual", choices=[
                ("manual", "Legacy manual"), ("scheduled", "Scheduled brief"),
                ("chat", "Smart chat"), ("voice", "Smart voice")])),
    ]
