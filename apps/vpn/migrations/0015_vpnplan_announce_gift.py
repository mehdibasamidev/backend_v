from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("vpn", "0014_import_yalda_gifts")]
    operations = [
        migrations.AddField(
            model_name="vpnplan",
            name="announce_gift",
            field=models.BooleanField(default=False, help_text="Notify eligible Telegram users once the gift becomes available."),
        ),
    ]
