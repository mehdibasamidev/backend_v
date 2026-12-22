import uuid

from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("vpn", "0012_provisionalaccessconfig"), migrations.swappable_dependency(settings.AUTH_USER_MODEL)]

    operations = [
        migrations.AddField(model_name="vpnplan", name="is_gift", field=models.BooleanField(default=False)),
        migrations.AddField(model_name="vpnplan", name="gift_code", field=models.CharField(blank=True, max_length=80)),
        migrations.AddField(model_name="vpnplan", name="max_purchases_per_user", field=models.PositiveIntegerField(default=0, help_text="0 = unlimited; gifts require a limit.")),
        migrations.AddField(model_name="vpnplan", name="max_purchases_total", field=models.PositiveIntegerField(default=0, help_text="0 = unlimited.")),
        migrations.AddField(model_name="vpnplan", name="available_from", field=models.DateTimeField(blank=True, null=True)),
        migrations.AddField(model_name="vpnplan", name="available_until", field=models.DateTimeField(blank=True, null=True)),
        migrations.AddField(model_name="uservpnsubscription", name="is_gift", field=models.BooleanField(default=False, editable=False)),
        migrations.CreateModel(
            name="GiftRedemption",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("plan_key", models.UUIDField(db_index=True)),
                ("plan_name", models.CharField(max_length=100)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("activated_at", models.DateTimeField(blank=True, null=True)),
                ("subscription", models.OneToOneField(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="gift_redemption", to="vpn.uservpnsubscription")),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="gift_redemptions", to=settings.AUTH_USER_MODEL)),
            ],
            options={"indexes": [models.Index(fields=["plan_key", "user"], name="vpn_gift_plan_user_idx")]},
        ),
    ]
