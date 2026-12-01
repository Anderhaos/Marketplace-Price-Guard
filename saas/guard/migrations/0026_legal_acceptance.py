from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion
import django.utils.timezone


class Migration(migrations.Migration):
    dependencies = [("guard", "0025_ozon_managed_minimum"), migrations.swappable_dependency(settings.AUTH_USER_MODEL)]
    operations = [
        migrations.CreateModel(name="LegalAcceptance", fields=[
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("kind", models.CharField(max_length=16, choices=[("offer","Оферта"),("personal_data","Персональные данные")])),
            ("edition", models.CharField(max_length=32)),
            ("accepted_at", models.DateTimeField(default=django.utils.timezone.now)),
            ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="nosale_legal_acceptances", to=settings.AUTH_USER_MODEL)),
        ], options={"constraints":[models.UniqueConstraint(fields=("user","kind","edition"), name="one_legal_acceptance_per_edition")]}),
    ]
