from django.db import migrations


def remove_foreign_transfers(apps, schema_editor):
    Transfer = apps.get_model("ledger", "Transfer")
    Transfer.objects.filter(is_foreign=True).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("ledger", "0017_financialsnapshotjustification"),
    ]

    operations = [
        migrations.RunPython(remove_foreign_transfers, migrations.RunPython.noop),
        migrations.DeleteModel(name="UserConnection"),
        migrations.RemoveConstraint(
            model_name="transfer",
            name="unique_transfer_request_token_per_user",
        ),
        migrations.RemoveField(model_name="account", name="is_public"),
        migrations.RemoveField(model_name="transfer", name="idempotency_token"),
        migrations.RemoveField(model_name="transfer", name="is_foreign"),
        migrations.RemoveField(model_name="transfer", name="responded_at"),
        migrations.RemoveField(model_name="transfer", name="status"),
    ]
