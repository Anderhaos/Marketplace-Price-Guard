from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("push", "0004_budget_notice"), ("billing", "0032_formula_payment_snapshot")]
    operations = [
        migrations.AlterField(model_name="pushmessage", name="kind",
            field=models.CharField(max_length=12, choices=[
                ("event","Event"), ("digest","Digest"), ("smart","Smart brief"),
                ("budget","WB API budget"), ("volume","Paid catalogue volume")])),
        migrations.AddField(model_name="pushmessage", name="volume_grant",
            field=models.OneToOneField(null=True, blank=True, editable=False,
                on_delete=django.db.models.deletion.CASCADE, related_name="volume_notice",
                to="billing.accessgrant")),
    ]
