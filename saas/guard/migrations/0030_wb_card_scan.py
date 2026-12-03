from django.db import migrations,models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("guard","0029_wb_paid_scan_and_status_source")]
    operations = [
        migrations.CreateModel(name="WBCardScan",fields=[
            ("id",models.BigAutoField(auto_created=True,primary_key=True,serialize=False,verbose_name="ID")),
            ("generation",models.UUIDField(unique=True,editable=False)),
            ("rules_version",models.PositiveIntegerField()),
            ("started_at",models.DateTimeField()),
            ("updated_at",models.DateTimeField(db_index=True)),
            ("cursor",models.JSONField(default=dict)),
            ("complete",models.BooleanField(default=False)),
            ("count",models.PositiveIntegerField(default=0)),
            ("account",models.OneToOneField(on_delete=django.db.models.deletion.CASCADE,
                related_name="wb_card_scan",to="guard.guardaccount")),
        ]),
        migrations.CreateModel(name="WBCardScanItem",fields=[
            ("id",models.BigAutoField(auto_created=True,primary_key=True,serialize=False,verbose_name="ID")),
            ("nm_id",models.PositiveBigIntegerField()),
            ("title",models.CharField(max_length=500,blank=True)),
            ("photo_url",models.URLField(blank=True)),
            ("scan",models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                related_name="items",to="guard.wbcardscan")),
        ],options={"constraints":[models.UniqueConstraint(fields=("scan","nm_id"),name="one_wb_card_scan_item_per_nm")]}),
    ]
