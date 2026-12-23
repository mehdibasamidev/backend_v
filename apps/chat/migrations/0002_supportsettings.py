from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("chat", "0001_initial"), migrations.swappable_dependency(settings.AUTH_USER_MODEL)]
    operations = [
        migrations.CreateModel(
            name="SupportSettings",
            fields=[
                ("id", models.PositiveSmallIntegerField(default=1, editable=False, primary_key=True, serialize=False)),
                ("legacy_user_id", models.UUIDField(blank=True, editable=False, null=True)),
                ("user", models.ForeignKey(blank=True, null=True, limit_choices_to={"is_active": True, "is_staff": True}, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to=settings.AUTH_USER_MODEL)),
            ],
            options={"verbose_name_plural": "Support settings", "constraints": [models.CheckConstraint(check=models.Q(id=1), name="single_support_settings")]},
        ),
    ]
