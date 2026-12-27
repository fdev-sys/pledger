from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("ledger", "0024_account_view_grant"),
    ]

    operations = [
        migrations.AddField(
            model_name="accountviewgrant",
            name="revocation_reason",
            field=models.CharField(
                blank=True,
                choices=[
                    ("owner", "Owner revoked"),
                    ("suspicious", "Suspicious activity"),
                    ("account_closed", "Account closed"),
                ],
                max_length=20,
            ),
        ),
    ]
