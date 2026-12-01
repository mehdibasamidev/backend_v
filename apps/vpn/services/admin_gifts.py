"""
Send a gift (a wallet credit) to a group of customers and tell them about
it in Telegram.

A gift is a wallet credit with its own source and Jalali period, so the
panel can rank buyers of one period (a month, or the last 3/6/12 months)
and skip whoever already got that period's gift. The Telegram message goes
through the broadcast outbox - the web container still never talks to
Telegram.
"""

import uuid
from decimal import Decimal

from django.db import transaction
from django.db.models import Count

from apps.account.models import AdminActionKind
from apps.account.services.audit import record
from apps.bot.services.broadcast import queue_direct_message
from apps.referral.models import WalletAdjustment, WalletAdjustmentSource
from apps.referral.services.rewards import adjust_wallet, lock_reward_users
from apps.vpn.services.gift_cycles import fa_digits, parse_period
from config.utils.exceptions import BadRequestException

ORDINALS = {
    1: "اولین", 2: "دومین", 3: "سومین", 4: "چهارمین", 5: "پنجمین",
    6: "ششمین", 7: "هفتمین", 8: "هشتمین", 9: "نهمین", 10: "دهمین",
    11: "یازدهمین", 12: "دوازدهمین", 13: "سیزدهمین", 14: "چهاردهمین",
    15: "پانزدهمین", 16: "شانزدهمین", 17: "هفدهمین", 18: "هجدهمین",
    19: "نوزدهمین", 20: "بیستمین",
}


def fa_amount(value):
    amount = Decimal(value)
    text = f"{amount:,.0f}" if amount == amount.to_integral_value() else f"{amount:,.2f}"
    return fa_digits(text)


def gift_ordinal(count):
    return ORDINALS.get(count, f"{fa_digits(count)}امین")


def gift_message(amount, label, count):
    return (
        f"🎉 تبریک! {fa_amount(amount)} تومان هدیهٔ {label} به کیف پولت اضافه شد.\n"
        f"این {gift_ordinal(count)} گیفت توئه؛ ممنون که با ما هستی ❤️"
    )


def _gift_once(user, amount, window, admin, note):
    """Credit one wallet unless this period's gift was already sent."""
    with transaction.atomic():
        lock_reward_users(user.pk)
        if WalletAdjustment.objects.filter(
            user=user,
            source=WalletAdjustmentSource.GIFT,
            gift_cycle=window["cycle"],
        ).exists():
            return None, 0
        adjustment = adjust_wallet(
            user, amount, note, admin,
            source=WalletAdjustmentSource.GIFT, gift_cycle=window["cycle"],
        )
        count = WalletAdjustment.objects.filter(
            user=user, source=WalletAdjustmentSource.GIFT,
        ).aggregate(total=Count("pk"))["total"]
        return adjustment, count


def send_gifts(*, users, amount, admin, cycle=None, months=None, note=""):
    """
    Gift every user in the list, skipping blocked accounts and anyone who
    already received this period's gift, and queue their congratulations.

    Returns a summary so the panel can say what actually happened instead of
    assuming every selected row was credited.
    """
    if not isinstance(amount, Decimal):
        amount = Decimal(str(amount))
    if amount <= 0:
        raise BadRequestException("The gift amount must be positive.")
    # The period is the gift campaign key: one gift per customer per
    # period, so the same names cannot collect again in the next run.
    window = parse_period(cycle=cycle, months=months)
    note = (note or "").strip() or f"هدیهٔ {window['label']}"
    gifted, skipped = [], []
    total = Decimal("0.00")
    without_telegram = 0
    for user in users:
        if not user.is_active:
            skipped.append({"id": str(user.pk), "reason": "blocked"})
            continue
        adjustment, count = _gift_once(user, amount, window, admin, note[:200])
        if adjustment is None:
            skipped.append({"id": str(user.pk), "reason": "already_gifted"})
            continue
        total += adjustment.amount
        sent = False
        try:
            queue_direct_message(
                request_id=uuid.uuid4(),
                message=gift_message(adjustment.amount, window["label"], count),
                user=user,
                admin=admin,
            )
            sent = True
        except BadRequestException:
            # Wallet credit still stands; the panel reports the missing chat.
            without_telegram += 1
        record(
            admin, user, AdminActionKind.GIFT,
            f"{adjustment.amount} - {window['label']} - "
            f"{gift_ordinal(count)} gift",
        )
        gifted.append({
            "id": str(user.pk),
            "amount": str(adjustment.amount),
            "gift_number": count,
            "telegram_sent": sent,
        })
    return {
        "cycle": window["cycle"],
        "label": window["label"],
        "amount": str(amount),
        "gifted_count": len(gifted),
        "total_amount": str(total),
        "already_gifted_count": sum(
            1 for row in skipped if row["reason"] == "already_gifted"
        ),
        "blocked_count": sum(1 for row in skipped if row["reason"] == "blocked"),
        "no_telegram_count": without_telegram,
        "gifted": gifted,
        "skipped": skipped,
    }
