import logging
from datetime import timedelta

from asgiref.sync import sync_to_async
from django.db import close_old_connections, transaction
from django.utils import timezone
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError

from apps.bot.models import TelegramBroadcast, TelegramBroadcastDelivery, TelegramProfile
from apps.bot.services.formatting import duration_label, fa_number
from apps.vpn.models import GiftRedemption, VpnPlan
from apps.vpn.services.plan_availability import available_plans, plan_unavailable_reason
from config.utils.exceptions import BadRequestException

logger = logging.getLogger("apps")


@transaction.atomic
def queue_broadcast(*, request_id, message, admin):
    broadcast, created = TelegramBroadcast.objects.get_or_create(
        pk=request_id, defaults={"message": message, "created_by": admin},
    )
    if not created:
        if broadcast.created_by_id != admin.pk or broadcast.message != message:
            raise BadRequestException("This broadcast request ID is already in use.")
        return broadcast, broadcast.deliveries.count()
    chat_ids = TelegramProfile.objects.order_by("pk").values_list("telegram_user_id", flat=True)
    deliveries = []
    count = 0
    for chat_id in chat_ids.iterator(chunk_size=500):
        deliveries.append(TelegramBroadcastDelivery(broadcast=broadcast, chat_id=chat_id))
        count += 1
        if len(deliveries) == 500:
            TelegramBroadcastDelivery.objects.bulk_create(deliveries)
            deliveries.clear()
    TelegramBroadcastDelivery.objects.bulk_create(deliveries)
    return broadcast, count


def gift_announcement_message(plan):
    volume = "نامحدود" if plan.is_unlimited_volume else f"{fa_number(plan.volume_gb)} گیگابایت"
    return (
        "🎉 یک هدیه جدید برای شما!\n\n"
        f"🎁 {plan.name}\n"
        f"📶 حجم: {volume}\n"
        f"⏳ اعتبار: {duration_label(plan.duration_days)}\n"
        "💰 کاملاً رایگان"
    )


@transaction.atomic
def _queue_gift_announcement(plan_key):
    plan = VpnPlan.objects.select_for_update().filter(
        pk=plan_key, is_gift=True, announce_gift=True,
    ).first()
    if plan is None or plan_unavailable_reason(plan):
        return
    broadcast, created = TelegramBroadcast.objects.get_or_create(
        gift_plan_key=plan.pk, defaults={"message": gift_announcement_message(plan)},
    )
    if not created:
        return

    recipients = TelegramProfile.objects.filter(user__is_active=True).exclude(
        user_id__in=GiftRedemption.objects.filter(plan_key=plan.pk).values("user_id"),
    ).order_by("pk").values_list("telegram_user_id", flat=True)
    batch = []
    for chat_id in recipients.iterator(chunk_size=500):
        batch.append(TelegramBroadcastDelivery(broadcast=broadcast, chat_id=chat_id))
        if len(batch) == 500:
            TelegramBroadcastDelivery.objects.bulk_create(batch)
            batch.clear()
    TelegramBroadcastDelivery.objects.bulk_create(batch)


def queue_due_gift_announcements():
    # A unique campaign key and the plan row lock keep edits, restarts and
    # multiple worker processes from notifying the same audience twice.
    announced = TelegramBroadcast.objects.filter(gift_plan_key__isnull=False).values("gift_plan_key")
    plans = available_plans().filter(is_gift=True, announce_gift=True).exclude(pk__in=announced)
    for plan_key in list(plans.values_list("pk", flat=True)):
        _queue_gift_announcement(plan_key)


def _gift_delivery_payload(plan_key, chat_id):
    plan = VpnPlan.objects.filter(pk=plan_key, is_gift=True, announce_gift=True).first()
    profile = TelegramProfile.objects.select_related("user").filter(telegram_user_id=chat_id).first()
    # Eligibility may change while the broadcast waits in the outbox.
    if plan is None or profile is None or profile.user is None or not profile.user.is_active:
        return None
    if plan_unavailable_reason(plan, profile.user):
        return None
    if GiftRedemption.objects.filter(plan_key=plan.pk, user_id=profile.user_id).exists():
        return None
    return gift_announcement_message(plan)


@transaction.atomic
def queue_direct_message(*, request_id, message, user, admin):
    """
    Queue a one-off message to a single customer's Telegram chat.

    Reuses the broadcast outbox: the web container still never talks to
    Telegram, and the bot worker drains it with every other delivery.
    """
    profile = getattr(user, "telegram_profile", None)
    if profile is None:
        raise BadRequestException("This user has no Telegram account to message.")
    broadcast, created = TelegramBroadcast.objects.get_or_create(
        pk=request_id, defaults={"message": message, "created_by": admin},
    )
    if not created:
        if broadcast.created_by_id != admin.pk or broadcast.message != message:
            raise BadRequestException("This message request ID is already in use.")
        return broadcast, 0
    TelegramBroadcastDelivery.objects.create(
        broadcast=broadcast, chat_id=profile.telegram_user_id,
    )
    return broadcast, 1


@transaction.atomic
def _claim():
    now = timezone.now()
    delivery = TelegramBroadcastDelivery.objects.select_for_update(skip_locked=True).filter(
        state="pending", next_attempt_at__lte=now,
    ).order_by("next_attempt_at", "pk").first()
    if delivery is None:
        return None
    # Reserve before calling Telegram so another bot worker won't take it.
    delivery.next_attempt_at = now + timedelta(minutes=5)
    delivery.save(update_fields=["next_attempt_at"])
    return delivery.pk, delivery.chat_id, delivery.broadcast.message, delivery.broadcast.gift_plan_key


def _update(delivery_id, **fields):
    TelegramBroadcastDelivery.objects.filter(pk=delivery_id).update(**fields)


async def deliver_broadcasts(bot):
    await sync_to_async(close_old_connections)()
    await sync_to_async(queue_due_gift_announcements)()
    for _ in range(10):
        claimed = await sync_to_async(_claim)()
        if claimed is None:
            return
        delivery_id, chat_id, message, gift_plan_key = claimed
        keyboard = None
        if gift_plan_key:
            message = await sync_to_async(_gift_delivery_payload)(gift_plan_key, chat_id)
            if message is None:
                await sync_to_async(_update)(delivery_id, state="unavailable")
                continue
            keyboard = InlineKeyboardMarkup([[
                InlineKeyboardButton("🎁 دریافت هدیه", callback_data=f"plan:view:{gift_plan_key}"),
            ]])
        try:
            if keyboard is None:
                await bot.send_message(chat_id=chat_id, text=message)
            else:
                await bot.send_message(chat_id=chat_id, text=message, reply_markup=keyboard)
        except (Forbidden, BadRequest):
            await sync_to_async(_update)(delivery_id, state="unavailable")
        except RetryAfter as exc:
            delay = exc.retry_after
            if not isinstance(delay, timedelta):
                delay = timedelta(seconds=delay)
            await sync_to_async(_update)(delivery_id, next_attempt_at=timezone.now() + delay)
            return
        except TelegramError as exc:
            logger.warning("Broadcast delivery %s failed (%s); will retry", delivery_id, type(exc).__name__)
            return
        else:
            await sync_to_async(_update)(delivery_id, state="sent")
