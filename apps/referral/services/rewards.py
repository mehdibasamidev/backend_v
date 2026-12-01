from decimal import Decimal, ROUND_DOWN

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from apps.referral.models import (
    CheckoutRewardUse,
    Referral,
    ReferralReward,
    ReferralSettings,
    RewardKind,
    WalletAdjustment,
)
from apps.vpn.models import PaymentProof, PaymentProofKindChoices
from config.utils.exceptions import BadRequestException


ZERO = Decimal("0.00")


def lock_reward_users(*user_ids):
    # Checkout, approval and Telegram account merge share the same lock
    # order, so credits and reservations always follow the current owner.
    return list(
        get_user_model().objects.select_for_update(no_key=True).filter(pk__in=user_ids).order_by("pk")
    )


def _purchase_referral(buyer_id):
    return (
        Referral.objects.filter(referred_user_id=buyer_id, referrer__isnull=False)
        .exclude(referrer_id=buyer_id)
        .first()
    )


def lock_purchase_referral(proof):
    if (
        proof.kind != PaymentProofKindChoices.PURCHASE
        or proof.amount == ZERO
    ):
        return None

    buyer_id = proof.subscription.user_id
    referral = _purchase_referral(buyer_id)
    account_ids = [buyer_id]
    if referral:
        account_ids.append(referral.referrer_id)
    users = {user.pk: user for user in lock_reward_users(*account_ids)}

    # A Telegram merge might have finished while we waited for those rows.
    current = _purchase_referral(buyer_id)
    if (
        not PaymentProof.objects.filter(pk=proof.pk, subscription__user_id=buyer_id).exists()
        or (current and (not referral or current.referrer_id != referral.referrer_id))
    ):
        raise BadRequestException("The buyer's referral account changed. Review the payment again.")
    if current and users[current.referrer_id].is_active:
        return current
    return None


def paid_purchases(buyer_id):
    return PaymentProof.objects.filter(
        subscription__user_id=buyer_id,
        kind=PaymentProofKindChoices.PURCHASE,
        is_approved=True,
    ).filter(Q(amount__gt=ZERO) | Q(amount__isnull=True, subscription__price__gt=ZERO))


def award_first_purchase(proof, referral, *, policy=None):
    if referral is None or referral.is_rewarded:
        return False
    policy = policy or ReferralSettings.get_solo()
    if policy.reward_kind == RewardKind.DISABLED:
        return False
    amount = proof.amount if proof.amount is not None else proof.subscription.price
    if amount <= ZERO:
        return False

    first = paid_purchases(referral.referred_user_id).order_by(
        "reviewed_at", "created_at", "pk",
    ).values_list("pk", flat=True).first()
    if first != proof.pk:
        return False

    ReferralReward.objects.create(
        referral=referral, purchase=proof, user_id=referral.referrer_id,
        kind=policy.reward_kind, value=policy.reward_value,
    )
    referral.is_rewarded = True
    referral.rewarded_at = timezone.now()
    referral.save(update_fields=["is_rewarded", "rewarded_at"])
    return True


def wallet_balance(user):
    credits = ReferralReward.objects.filter(user=user, kind=RewardKind.WALLET).aggregate(
        total=Sum("value", default=ZERO),
    )["total"]
    # Manual credits and debits by staff. Subtracted from credits rather than
    # merged into them so a correction never reads as a referral reward.
    adjustments = WalletAdjustment.objects.filter(user=user).aggregate(
        total=Sum("amount", default=ZERO),
    )["total"]
    reserved_or_spent = CheckoutRewardUse.objects.filter(user=user, released_at__isnull=True).aggregate(
        total=Sum("wallet_amount", default=ZERO),
    )["total"]
    return credits + adjustments - reserved_or_spent


def adjust_wallet(user, amount, note, admin, *, source="manual", gift_cycle=""):
    """
    Apply one manual wallet change from the admin panel.

    Debits may not take the balance below zero, so a correction can never
    leave the customer owing money they did not agree to. Locked so two
    admins (or a checkout) cannot both spend the same balance.
    """
    if not isinstance(amount, Decimal):
        amount = Decimal(str(amount))
    if amount == ZERO:
        raise BadRequestException("Enter a non-zero amount.")
    with transaction.atomic():
        lock_reward_users(user.pk)
        if amount < ZERO and wallet_balance(user) + amount < ZERO:
            raise BadRequestException(
                "The debit is larger than the current wallet balance."
            )
        return WalletAdjustment.objects.create(
            user=user, amount=amount, note=note, created_by=admin,
            source=source, gift_cycle=gift_cycle,
        )


def available_discounts(user):
    reserved = CheckoutRewardUse.objects.filter(released_at__isnull=True, discount__isnull=False)
    return ReferralReward.objects.filter(user=user, kind=RewardKind.DISCOUNT).exclude(
        pk__in=reserved.values("discount_id"),
    ).order_by("-value", "created_at", "pk")


def wallet_summary(user):
    discounts = list(available_discounts(user).values_list("value", flat=True))
    pending = CheckoutRewardUse.objects.filter(
        user=user, released_at__isnull=True, proof__is_approved__isnull=True,
    ).aggregate(total=Sum("wallet_amount", default=ZERO))["total"]
    recent = [
        {
            "kind": reward.kind, "value": str(reward.value), "note": "",
            "created_at": reward.created_at,
        }
        for reward in ReferralReward.objects.filter(user=user)[:20]
    ]
    # Manual corrections and gifts belong in the same history: a balance
    # that moved with no visible row reads as a bug to the customer.
    recent += [
        {
            "kind": "gift" if item.source == "gift" else "adjustment",
            "value": str(item.amount), "note": item.note,
            "created_at": item.created_at,
        }
        for item in WalletAdjustment.objects.filter(user=user)[:20]
    ]
    recent.sort(key=lambda row: row["created_at"], reverse=True)
    return {
        "balance": str(wallet_balance(user)),
        "reserved": str(pending),
        "available_discounts": [str(percent) for percent in discounts],
        "recent_rewards": recent[:20],
    }


def quote_checkout_rewards(user, price):
    wallet_amount = max(ZERO, min(price, wallet_balance(user)))
    discount = available_discounts(user).first()
    discount_amount = (
        (price * discount.value / 100).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        if discount else ZERO
    )
    return wallet_amount, discount, discount_amount


def release_checkout_reward(proof):
    CheckoutRewardUse.objects.filter(proof=proof, released_at__isnull=True).update(released_at=timezone.now())
