from django.core.validators import MaxValueValidator
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("billing", "0018_marketplace_api_metering")]
    operations = [
        migrations.AddField(
            model_name="owneroperationssettings",
            name="wb_card_refresh_minutes",
            field=models.PositiveIntegerField(default=0, validators=[MaxValueValidator(10080)],
                verbose_name="Интервал обновления карточек WB, минут",
                help_text="0 — прежнее обновление в каждом цикле. Положительное значение — независимая периодичность метаданных после проверки цен."),
        ),
    ]
