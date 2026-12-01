import logging
from datetime import timedelta

from asgiref.sync import sync_to_async
from django.db import close_old_connections, transaction
from django.utils import timezone
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError

from apps.bot.models import TelegramBroadcast, TelegramBroadcastDelivery, TelegramProfile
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
    return delivery.pk, delivery.chat_id, delivery.broadcast.message


def _update(delivery_id, **fields):
    TelegramBroadcastDelivery.objects.filter(pk=delivery_id).update(**fields)


async def deliver_broadcasts(bot):
    await sync_to_async(close_old_connections)()
    for _ in range(10):
        claimed = await sync_to_async(_claim)()
        if claimed is None:
            return
        delivery_id, chat_id, message = claimed
        try:
            await bot.send_message(chat_id=chat_id, text=message)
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
