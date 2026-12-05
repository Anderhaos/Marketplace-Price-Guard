from django.db import migrations, models
import django.core.validators
import django.db.models.deletion
import uuid


class Migration(migrations.Migration):
    dependencies = [("guard", "0041_owner_mcp_proposals")]
    operations = [
        migrations.CreateModel(name="ProductEconomics", fields=[
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            *[(name, models.DecimalField(blank=True, decimal_places=2, max_digits=12, null=True,
                validators=[django.core.validators.MinValueValidator(0), django.core.validators.MaxValueValidator(1000000000)]))
              for name in ("cost_rub","logistics_rub","returns_rub","other_rub")],
            *[(name, models.DecimalField(blank=True, decimal_places=2, max_digits=5, null=True,
                validators=[django.core.validators.MinValueValidator(0), django.core.validators.MaxValueValidator(100)]))
              for name in ("commission_pct","target_margin_pct")],
            ("revision", models.UUIDField(default=uuid.uuid4, editable=False)),
            ("updated_at", models.DateTimeField(auto_now=True)),
            ("product", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name="economics", to="guard.product")),
        ]),
    ]
