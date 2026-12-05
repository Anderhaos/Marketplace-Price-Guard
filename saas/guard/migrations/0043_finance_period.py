from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("guard", "0042_product_economics")]
    operations = [
        migrations.AddField(model_name="financesnapshot",name="mode",field=models.CharField(default="service",max_length=16)),
        migrations.AddField(model_name="financesnapshot",name="period_identity",field=models.CharField(blank=True,editable=False,max_length=64)),
        migrations.AddField(model_name="financesnapshot",name="period_start",field=models.DateField(blank=True,null=True)),
        migrations.AddField(model_name="financesnapshot",name="period_end",field=models.DateField(blank=True,null=True)),
    ]
