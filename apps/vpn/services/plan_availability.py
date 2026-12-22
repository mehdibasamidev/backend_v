from django.db.models import Q
from django.utils import timezone

from apps.vpn.models import GiftRedemption, SubscriptionStatusChoices, UserVpnSubscription, VpnPlan
from config.utils.exceptions import BadRequestException


MESSAGES = {
    "unavailable": "این پلن دیگر در دسترس نیست.",
    "limit_reached": "شما قبلاً سهمیه دریافت این پلن را استفاده کرده‌اید.",
    "sold_out": "ظرفیت دریافت این پلن تکمیل شده است.",
}


def available_plans():
    now = timezone.now()
    return VpnPlan.objects.filter(is_active=True).filter(
        Q(available_from__isnull=True) | Q(available_from__lte=now),
        Q(available_until__isnull=True) | Q(available_until__gt=now),
    )


def plan_orders(plan):
    if plan.is_gift:
        return GiftRedemption.objects.filter(plan_key=plan.pk)
    return UserVpnSubscription.objects.filter(plan=plan).exclude(
        status=SubscriptionStatusChoices.REJECTED, started_at__isnull=True,
    )


def plan_unavailable_reason(plan, user=None):
    now = timezone.now()
    if (not plan.is_active or (plan.available_from and plan.available_from > now)
            or (plan.available_until and plan.available_until <= now)):
        return "unavailable"
    if not plan.max_purchases_per_user and not plan.max_purchases_total:
        return None
    orders = plan_orders(plan)
    if user and plan.max_purchases_per_user and orders.filter(user=user).count() >= plan.max_purchases_per_user:
        return "limit_reached"
    if plan.max_purchases_total and orders.count() >= plan.max_purchases_total:
        return "sold_out"
    return None


def check_plan_available(plan, user):
    reason = plan_unavailable_reason(plan, user)
    if reason:
        raise BadRequestException(MESSAGES[reason])


def eligible_gift_plans(user):
    if user is None or not user.is_active:
        return []
    return [
        plan for plan in available_plans().filter(is_gift=True)
        if plan_unavailable_reason(plan, user) is None
    ]
