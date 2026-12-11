from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("billing", "0015_payment_refund_attempt")]
    operations = [
        migrations.AddField(model_name="owneroperationssettings", name="ozon_writes_enabled",
            field=models.BooleanField(default=False, verbose_name="Разрешить автоматическую защиту Ozon",
                help_text="Допуск к записи Ozon. Требуются проверенные права API, активный тариф и явное включение защиты или применение правила продавцом. Не включает защиту за продавца.")),
    ]
