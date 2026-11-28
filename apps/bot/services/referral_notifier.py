import logging
from datetime import timedelta

from asgiref.sync import sync_to_async
from django.db import close_old_connections
from django.db.models import Q
from django.utils import timezone
from telegram.error import BadRequest, Forbidden, TelegramError

from apps.bot.services.formatting import fa_decimal_amount
from apps.referral.models import ReferralReward, RewardKind

logger = logging.getLogger("apps")


def _pending():
    close_old_connections()
    cutoff = timezone.now() - timedelta(minutes=5)
    return list(
        ReferralReward.objects.filter(
            telegram_notice_state="pending",
            user__telegram_profile__isnull=False,
        ).filter(
            Q(telegram_notice_attempted_at__isnull=True)
            | Q(telegram_notice_attempted_at__lt=cutoff)
        ).select_related(
            "user__telegram_profile", "referral__referred_user",
        ).order_by("created_at", "pk")[:20]
    )


def _claim(reward_id):
    now = timezone.now()
    return ReferralReward.objects.filter(pk=reward_id, telegram_notice_state="pending").filter(
        Q(telegram_notice_attempted_at__isnull=True)
        | Q(telegram_notice_attempted_at__lt=now - timedelta(minutes=5))
    ).update(telegram_notice_attempted_at=now)


def _update(reward_id, **fields):
    ReferralReward.objects.filter(pk=reward_id).update(**fields)


async def notify_referral_rewards(bot):
    for reward in await sync_to_async(_pending)():
        if not await sync_to_async(_claim)(reward.pk):
            continue
        friend = reward.referral.referred_user
        name = friend.full_name or friend.get_full_name() or friend.username or "دوستی که معرفی کردی"
        amount = fa_decimal_amount(reward.value)
        if reward.kind == RewardKind.WALLET:
            benefit = f"{amount} تومان به کیف پولت اضافه شد."
        else:
            benefit = f"یک تخفیف {amount}٪ به حسابت اضافه شد."
        try:
            await bot.send_message(
                chat_id=reward.user.telegram_profile.telegram_user_id,
                text=f"🎉 {name} با کد معرفی‌ات ثبت‌نام کرد و اولین خریدش تأیید شد.\n{benefit}",
            )
        except (Forbidden, BadRequest):
            await sync_to_async(_update)(reward.pk, telegram_notice_state="unavailable")
        except TelegramError as exc:
            logger.warning("Referral notice %s failed (%s); will retry", reward.pk, type(exc).__name__)
        else:
            await sync_to_async(_update)(reward.pk, telegram_notice_state="sent")
