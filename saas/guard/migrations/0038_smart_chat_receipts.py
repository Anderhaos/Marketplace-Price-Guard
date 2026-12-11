from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("guard", "0037_smart_action_proposals")]
    operations = [
        migrations.AddField(model_name="assistantairequest", name="request_id",
                            field=models.UUIDField(null=True, blank=True, editable=False)),
        migrations.AlterField(model_name="assistantairequest", name="source",
            field=models.CharField(max_length=12, default="manual",
                choices=[("manual", "Legacy manual"), ("scheduled", "Scheduled brief"), ("chat", "Smart chat")])),
        migrations.AddConstraint(model_name="assistantairequest",
            constraint=models.UniqueConstraint(fields=("account", "request_id"), name="unique_smart_chat_request")),
        migrations.AddField(model_name="assistantmessage", name="ai_request",
            field=models.OneToOneField(null=True, blank=True, related_name="chat_message",
                on_delete=django.db.models.deletion.SET_NULL, to="guard.assistantairequest")),
    ]
