from django.db import migrations, models


def backfill_verified_connections(apps, schema_editor):
    # Existing credentials were validated at connect time. No provider calls,
    # no price writes, no automatic choice between duplicate seller stores.
    from guard.store_identity import credential_identity
    Account = apps.get_model("guard", "GuardAccount")
    seen = set()
    for account in Account.objects.using(schema_editor.connection.alias).exclude(token_ciphertext="").iterator():
        try:
            identity = credential_identity(account.marketplace, account.token_ciphertext)
        except Exception:
            raise RuntimeError("Cannot establish identity of existing connection; review before migration.") from None
        key = (account.marketplace, identity)
        if key in seen:
            raise RuntimeError("Duplicate existing marketplace connections; reconcile before migration.")
        seen.add(key)
        Account.objects.using(schema_editor.connection.alias).filter(pk=account.pk).update(external_store_identity=identity)


class Migration(migrations.Migration):
    dependencies = [("guard", "0023_feedbackrategate")]
    operations = [
        migrations.AddField(model_name="guardaccount", name="external_store_identity",
            field=models.CharField(max_length=64, null=True, blank=True, editable=False)),
        migrations.RunPython(backfill_verified_connections, migrations.RunPython.noop),
        migrations.AddConstraint(model_name="guardaccount", constraint=models.UniqueConstraint(
            fields=("marketplace", "external_store_identity"), name="one_connection_per_market_store")),
    ]
