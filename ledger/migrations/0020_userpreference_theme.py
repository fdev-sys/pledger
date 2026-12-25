from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("ledger", "0019_userapikey"),
    ]

    operations = [
        migrations.AddField(
            model_name="userpreference",
            name="theme",
            field=models.CharField(
                choices=[("default", "Default"), ("fiori", "SAP Fiori")],
                default="default",
                max_length=10,
            ),
        ),
    ]
