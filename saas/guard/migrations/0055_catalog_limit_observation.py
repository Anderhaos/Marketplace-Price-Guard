from django.db import migrations, models

class Migration(migrations.Migration):
    dependencies = [("guard", "0054_market_price")]
    operations = [
        migrations.AddField(model_name="guardaccount",name="catalog_required_products",field=models.PositiveIntegerField(null=True,blank=True,editable=False)),
        migrations.AddField(model_name="guardaccount",name="catalog_required_at",field=models.DateTimeField(null=True,blank=True,editable=False)),
    ]
