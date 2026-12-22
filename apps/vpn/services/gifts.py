"""Claim and retire free occasion services, with a durable redemption record."""
import logging
import unicodedata

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.referral.services.rewards import lock_reward_users
from apps.vpn.models import (
    GiftRedemption, PlanSourceChoices, SubscriptionStatusChoices, UserVpnSubscription, VpnPlan,
)
from apps.vpn.services.plan_availability import check_plan_available
from apps.vpn.services.provisioning import activate_subscription, generate_xui_client_email
from apps.vpn.services.xui_client import ThreeXUiClient, XuiClientNotFound
from config.utils.exceptions import BadRequestException

logger = logging.getLogger("apps")


def normalize_gift_code(value):
    return unicodedata.normalize("NFKC", value or "").strip().casefold().translate(
        str.maketrans({"ي": "ی", "ك": "ک", "ى": "ی"})
    )


def import_legacy_gifts(plan):
    """When an existing free plan becomes a gift, bring its old orders into the limit."""
    if not plan.is_gift:
        return
    subscriptions = plan.subscriptions.filter(price=0).exclude(
        Q(payment_proofs__amount__gt=0) | Q(payment_proofs__reward_use__isnull=False)
        | Q(payment_proofs__referral_reward__isnull=False)
    ).exclude(status=SubscriptionStatusChoices.REJECTED, started_at__isnull=True)
    for subscription in subscriptions:
        GiftRedemption.objects.get_or_create(
            subscription=subscription,
            defaults={"user_id": subscription.user_id, "plan_key": plan.pk, "plan_name": plan.name,
                      "activated_at": subscription.started_at},
        )
        UserVpnSubscription.objects.filter(pk=subscription.pk).update(is_gift=True)
        if subscription.started_at:
            subscription.payment_proofs.filter(amount=0, is_approved__isnull=True).update(
                is_approved=True, reviewed_at=timezone.now(), applied_at=subscription.started_at,
                admin_notified_at=timezone.now(),
            )


@transaction.atomic
def reserve_gift(*, user, plan_id, code, request_id):
    locked = lock_reward_users(user.pk)
    if not locked or not locked[0].is_active:
        raise BadRequestException("لطفاً دوباره وارد حساب کاربری خود شوید.")
    # All claims for this campaign serialize on the plan row, including the last available slot.
    plan = VpnPlan.objects.select_for_update().filter(pk=plan_id, is_gift=True).first()
    if plan is None:
        raise BadRequestException("این هدیه دیگر در دسترس نیست.")
    existing = GiftRedemption.objects.filter(pk=request_id).first()
    if existing:
        if existing.user_id != user.pk or existing.plan_key != plan.pk:
            raise BadRequestException("درخواست نامعتبر است.")
        if existing.subscription_id is None:
            raise BadRequestException("این هدیه قبلاً دریافت شده است.")
        return existing.subscription_id
    pending = GiftRedemption.objects.filter(
        user=user, plan_key=plan.pk, subscription__status=SubscriptionStatusChoices.PENDING_APPROVAL,
        activated_at__isnull=True,
    ).first()
    if pending:
        return pending.subscription_id
    check_plan_available(plan, user)
    if normalize_gift_code(plan.gift_code) != normalize_gift_code(code) and plan.gift_code.strip():
        raise BadRequestException("کد دریافت هدیه صحیح نیست. دوباره امتحان کنید.")
    subscription = UserVpnSubscription.objects.create(
        user=user, source=PlanSourceChoices.FIXED, plan=plan, is_gift=True,
        volume_gb=plan.volume_gb, purchased_volume_gb=plan.volume_gb,
        duration_days=plan.duration_days, max_concurrent_users=plan.max_concurrent_users, price=0,
    )
    GiftRedemption.objects.create(
        id=request_id, user=user, plan_key=plan.pk, plan_name=plan.name, subscription=subscription,
    )
    return subscription.pk


@transaction.atomic
def _reserve_panel_name(subscription_id):
    subscription = UserVpnSubscription.objects.select_for_update(of=("self",)).select_related("user").filter(
        pk=subscription_id, is_gift=True, status=SubscriptionStatusChoices.PENDING_APPROVAL,
    ).first()
    if subscription and not subscription.xui_client_email:
        # Persist the label before the external write, so an ambiguous timeout can resume the same client.
        subscription.xui_client_email = generate_xui_client_email(
            subscription.user, panel_client=ThreeXUiClient(), strict=True,
        )
        subscription.save(update_fields=["xui_client_email", "updated_at"])


@transaction.atomic
def _activate_reserved_gift(subscription_id):
    subscription = UserVpnSubscription.objects.select_for_update(of=("self",)).select_related("plan", "user").filter(
        pk=subscription_id, is_gift=True,
    ).first()
    if subscription is None or subscription.status != SubscriptionStatusChoices.PENDING_APPROVAL:
        return subscription, False
    if not subscription.xui_client_email or not subscription.user.is_active:
        return subscription, False
    subscription = activate_subscription(subscription, resume_existing=True)
    now = timezone.now()
    GiftRedemption.objects.filter(subscription=subscription).update(activated_at=now)
    # Historical Yalda orders had a zero-amount text receipt.
    subscription.payment_proofs.filter(is_approved__isnull=True, amount=0).update(
        is_approved=True, reviewed_at=now, applied_at=now, admin_notified_at=now,
    )
    return subscription, True


def activate_gift(subscription_id):
    try:
        _reserve_panel_name(subscription_id)
        return _activate_reserved_gift(subscription_id)
    except Exception:
        logger.exception("Gift activation will be retried for %s", subscription_id)
        return UserVpnSubscription.objects.filter(pk=subscription_id, is_gift=True).first(), False


def claim_gift(*, user, plan_id, code="", request_id):
    subscription_id = reserve_gift(user=user, plan_id=plan_id, code=code, request_id=request_id)
    subscription, _ = activate_gift(subscription_id)
    if subscription is None:
        raise BadRequestException("این هدیه قبلاً دریافت شده است.")
    return subscription


def gift_finished(subscription):
    if not subscription.is_gift:
        return False
    if subscription.status in (
        SubscriptionStatusChoices.EXPIRED, SubscriptionStatusChoices.CANCELLED, SubscriptionStatusChoices.REJECTED,
    ):
        return True
    if subscription.status != SubscriptionStatusChoices.ACTIVE:
        return False
    if subscription.expires_at and subscription.expires_at <= timezone.now():
        return True
    total = subscription.total_traffic_bytes
    if total is None:
        total = subscription.volume_gb * 1024 ** 3
    return bool(total and subscription.used_traffic_bytes >= total)


@transaction.atomic
def retire_gift(subscription_id, *, missing=False):
    subscription = UserVpnSubscription.objects.select_for_update().filter(pk=subscription_id, is_gift=True).first()
    if subscription is None:
        return True
    if not missing and not gift_finished(subscription):
        return False
    if not missing and subscription.xui_client_email:
        client = ThreeXUiClient()
        try:
            client.get_client(subscription.xui_client_email)
            client.delete_client(subscription.xui_client_email)
        except XuiClientNotFound:
            pass
    # GiftRedemption survives this deletion, without the link or panel credentials.
    subscription.delete()
    return True
