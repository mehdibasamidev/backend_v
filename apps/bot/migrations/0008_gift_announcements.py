from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("bot", "0007_telegrambroadcast_telegrambroadcastdelivery")]
    operations = [
        migrations.AddField(
            model_name="telegramprofile", name="gift_menu_visible",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="telegrambroadcast", name="gift_plan_key",
            field=models.UUIDField(blank=True, null=True, unique=True),
        ),
    ]
