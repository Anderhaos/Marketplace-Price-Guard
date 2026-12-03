from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("guard", "0027_wb_card_freshness")]
    operations = [
        migrations.CreateModel(
            name="WBInventoryScan",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("generation", models.UUIDField(editable=False, unique=True)),
                ("rules_version", models.PositiveIntegerField()),
                ("started_at", models.DateTimeField()),
                ("updated_at", models.DateTimeField(db_index=True)),
                ("next_offset", models.PositiveIntegerField(default=0)),
                ("complete", models.BooleanField(default=False)),
                ("account", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name="wb_inventory_scan", to="guard.guardaccount")),
            ],
        ),
        migrations.CreateModel(
            name="WBInventoryScanItem",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("nm_id", models.PositiveBigIntegerField()),
                ("observed_at", models.DateTimeField()),
                ("vendor_code", models.CharField(blank=True, max_length=255)),
                ("discount", models.PositiveSmallIntegerField()),
                ("price", models.DecimalField(decimal_places=2, max_digits=14, null=True)),
                ("discounted_price", models.DecimalField(decimal_places=2, max_digits=14, null=True)),
                ("currency", models.CharField(default="RUB", max_length=3)),
                ("scan", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="items", to="guard.wbinventoryscan")),
            ],
            options={"constraints":[models.UniqueConstraint(fields=("scan", "nm_id"), name="one_wb_scan_item_per_nm")]},
        ),
    ]
