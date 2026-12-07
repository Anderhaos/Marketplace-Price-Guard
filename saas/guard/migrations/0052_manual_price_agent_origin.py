from django.db import migrations, models
from django.db.models import Exists, OuterRef


def backfill(apps,schema_editor):
    alias=schema_editor.connection.alias
    job=apps.get_model("guard","WBManualPriceEdit")
    proposal=apps.get_model("guard","SmartActionProposal")
    matched=proposal.objects.using(alias).filter(pk=OuterRef("pk"),account_id=OuterRef("account_id"))
    job.objects.using(alias).filter(Exists(matched)).update(agent_origin=True)


class Migration(migrations.Migration):
    dependencies=[("guard","0051_smart_orphan_receipt_cleanup")]
    operations=[
        migrations.AddField(model_name="wbmanualpriceedit",name="agent_origin",
                            field=models.BooleanField(default=False,editable=False)),
        migrations.RunPython(backfill,migrations.RunPython.noop),
    ]
