from django.db import migrations

def cleanup(apps,schema_editor):
    alias=schema_editor.connection.alias
    for name in ("SmartAdPauseReceipt","SmartReplyReceipt","SmartCardEditReceipt"):
        model=apps.get_model("guard",name)
        rows=model.objects.using(alias).filter(proposal__isnull=True)
        rows.filter(state__in=("prepared","ready"),sent_at__isnull=True).update(state="cancelled")
        if name=="SmartCardEditReceipt":
            rows.exclude(encrypted_plan="").update(encrypted_plan="")

class Migration(migrations.Migration):
    dependencies=[("guard","0050_smart_card_edit_receipt")]
    operations=[migrations.RunPython(cleanup,migrations.RunPython.noop)]
