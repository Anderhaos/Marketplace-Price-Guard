from django.db import migrations, models
import django.core.validators

def seed(apps, schema_editor):
    Tier = apps.get_model("billing", "StandardTierOffer")
    for tier, cap, amount in [("s",100,None),("m",1000,129000),("l",10000,399000)]:
        Tier.objects.using(schema_editor.connection.alias).get_or_create(tier=tier, defaults={
            "max_products":cap,"price_kopeks":amount,"published":False})

def unseed(apps, schema_editor):
    apps.get_model("billing","StandardTierOffer").objects.using(schema_editor.connection.alias).filter(published=False).delete()

class Migration(migrations.Migration):
    dependencies = [("billing","0028_protection_budget_reserve")]
    operations = [
        migrations.CreateModel(name="StandardTierOffer", fields=[
            ("tier",models.CharField(choices=[("s","S"),("m","M"),("l","L")],max_length=1,primary_key=True,serialize=False)),
            ("max_products",models.PositiveIntegerField(validators=[django.core.validators.MinValueValidator(1),django.core.validators.MaxValueValidator(100000)])),
            ("price_kopeks",models.PositiveIntegerField(blank=True,null=True,validators=[django.core.validators.MinValueValidator(100),django.core.validators.MaxValueValidator(10000000)],help_text="Для S цена берётся из действующего предложения Standard; здесь оставьте пусто.")),
            ("published",models.BooleanField(default=False,help_text="S включает сетку Standard. M/L доступны только после отдельной публикации и при опубликованном S.")),
            ("updated_at",models.DateTimeField(auto_now=True)),
        ], options={"ordering":["tier"],"verbose_name":"Размер тарифа Standard","verbose_name_plural":"Размеры тарифа Standard"}),
    ] + [
        op for name in ("accessgrant","subscriptionpayment") for op in (
            migrations.AddField(model_name=name,name="standard_tier",field=models.CharField(blank=True,default="",max_length=1,choices=[("s","S"),("m","M"),("l","L")])),
            migrations.AddField(model_name=name,name="standard_max_products",field=models.PositiveIntegerField(blank=True,null=True)),
        )
    ] + [migrations.RunPython(seed,unseed)]
