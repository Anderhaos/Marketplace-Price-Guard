from django.db import migrations, models
import django.core.validators


class Migration(migrations.Migration):
    dependencies = [("guard", "0031_wb_manual_price_edit")]
    operations = [
        migrations.AddField(model_name="product", name="price_floor_rub",
            field=models.PositiveIntegerField(blank=True,null=True,validators=[
                django.core.validators.MinValueValidator(1), django.core.validators.MaxValueValidator(2147483647)])),
        migrations.AddField(model_name="product",name="wb_price_facts",
            field=models.JSONField(blank=True,null=True,editable=False)),
        migrations.AddField(model_name="wbinventoryscanitem",name="wb_price_facts",
            field=models.JSONField(blank=True,null=True,editable=False)),
    ]
