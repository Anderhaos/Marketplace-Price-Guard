from django.db import migrations,models
from django.core.validators import MaxValueValidator

class Migration(migrations.Migration):
    dependencies=[("billing","0027_mcp_analytics_gate")]
    operations=[migrations.AddField(model_name="ownerapibudgetpolicy",name="protection_reserve_percent",
        field=models.PositiveSmallIntegerField(default=0,validators=[MaxValueValidator(100)]))]
