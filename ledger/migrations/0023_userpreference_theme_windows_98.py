from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("ledger", "0022_transaction_details_transfer_details"),
    ]

    operations = [
        migrations.AlterField(
            model_name="userpreference",
            name="theme",
            field=models.CharField(
                choices=[
                    ("default", "Default"),
                    ("fiori", "SAP Fiori"),
                    ("win98", "Windows 98"),
                ],
                default="default",
                max_length=10,
            ),
        ),
    ]
