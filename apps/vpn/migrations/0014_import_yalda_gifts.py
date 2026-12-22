from django.db import migrations
from django.db.models import Q
from django.utils import timezone


def import_yalda(apps, schema_editor):
    Plan = apps.get_model("vpn", "VpnPlan")
    Subscription = apps.get_model("vpn", "UserVpnSubscription")
    Redemption = apps.get_model("vpn", "GiftRedemption")
    Proof = apps.get_model("vpn", "PaymentProof")
    plans = Plan.objects.filter(price=0).filter(
        Q(name__icontains="یلدا") | Q(description__icontains="یلدا")
        | Q(name__icontains="yalda") | Q(subscriptions__payment_proofs__receipt_text__iexact="یلدا")
    ).exclude(duration_days=0, volume_gb=0).distinct()
    for plan in plans:
        plan.is_gift = True
        plan.gift_code = "یلدا"
        plan.max_purchases_per_user = 1
        plan.save(update_fields=["is_gift", "gift_code", "max_purchases_per_user"])
        subscriptions = Subscription.objects.filter(plan=plan, price=0).exclude(
            Q(payment_proofs__amount__gt=0) | Q(payment_proofs__reward_use__isnull=False)
            | Q(payment_proofs__referral_reward__isnull=False)
        ).exclude(status="rejected", started_at__isnull=True)
        for subscription in subscriptions:
            Redemption.objects.create(
                user_id=subscription.user_id, plan_key=plan.pk, plan_name=plan.name, subscription_id=subscription.pk,
                activated_at=subscription.started_at,
            )
            Subscription.objects.filter(pk=subscription.pk).update(is_gift=True)
            if subscription.started_at:
                Proof.objects.filter(subscription=subscription, amount=0, is_approved__isnull=True).update(
                    is_approved=True, reviewed_at=timezone.now(), applied_at=subscription.started_at,
                    admin_notified_at=timezone.now(),
                )


class Migration(migrations.Migration):
    dependencies = [("vpn", "0013_gift_plans"), ("referral", "0006_alter_walletadjustment_gift_cycle")]
    operations = [migrations.RunPython(import_yalda, migrations.RunPython.noop)]
