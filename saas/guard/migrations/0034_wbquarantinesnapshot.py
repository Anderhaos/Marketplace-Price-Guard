from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("guard", "0033_wb_manual_conflicts")]
    operations = [
        migrations.CreateModel(name="WBQuarantineSnapshot",fields=[
            ("id",models.BigAutoField(auto_created=True,primary_key=True,serialize=False,verbose_name="ID")),
            ("credential_digest",models.CharField(max_length=64,editable=False)),
            ("rows",models.JSONField(default=list)),
            ("staged_rows",models.JSONField(default=list)),
            ("next_offset",models.PositiveIntegerField(default=0)),
            ("requested_at",models.DateTimeField(null=True)),
            ("attempted_at",models.DateTimeField(null=True)),
            ("fetched_at",models.DateTimeField(null=True)),
            ("next_request_at",models.DateTimeField(null=True)),
            ("last_error",models.CharField(max_length=220,blank=True)),
            ("account",models.OneToOneField(on_delete=django.db.models.deletion.CASCADE,
                related_name="wb_quarantine",to="guard.guardaccount")),
        ]),
    ]
