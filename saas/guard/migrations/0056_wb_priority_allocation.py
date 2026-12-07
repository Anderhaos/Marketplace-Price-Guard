from django.db import migrations, models
import django.core.validators
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies=[("guard","0055_catalog_limit_observation"),("billing","0030_attempt_entity_bound")]
    operations=[
        migrations.AddField(model_name="guardaccount",name="wb_priority_retry_at",
            field=models.DateTimeField(null=True,blank=True,editable=False)),
        migrations.AddField(model_name="product",name="priority_interval_minutes",
            field=models.PositiveSmallIntegerField(null=True,blank=True,validators=[
                django.core.validators.MinValueValidator(1),django.core.validators.MaxValueValidator(1440)])),
        migrations.CreateModel(name="WBPriorityAllocation",fields=[
            ("id",models.BigAutoField(auto_created=True,primary_key=True,serialize=False,verbose_name="ID")),
            ("provider_identity",models.CharField(max_length=64,editable=False)),
            ("enabled",models.BooleanField(default=False)),
            ("max_products",models.PositiveSmallIntegerField(validators=[django.core.validators.MinValueValidator(1),django.core.validators.MaxValueValidator(1000)])),
            ("min_minutes",models.PositiveSmallIntegerField(validators=[django.core.validators.MinValueValidator(1),django.core.validators.MaxValueValidator(1440)])),
            ("monthly_surcharge_kopecks",models.PositiveIntegerField(validators=[django.core.validators.MinValueValidator(100),django.core.validators.MaxValueValidator(10000000)])),
            ("approval_ref",models.CharField(max_length=128)),
            ("updated_at",models.DateTimeField(auto_now=True)),
            ("account",models.OneToOneField(on_delete=django.db.models.deletion.CASCADE,related_name="wb_priority_allocation",to="guard.guardaccount")),
            ("grant",models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,to="billing.accessgrant")),
        ],options={"verbose_name":"Расширение частоты WB","verbose_name_plural":"Расширения частоты WB"}),
    ]
