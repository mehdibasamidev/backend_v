"""Keep bot-visible service usage fresh and send one renewal-cycle warning.

The panel remains the source of truth. This worker lives next to Telegram
long-polling because sending a customer message belongs to the one process
that owns the bot connection; it also means no separate cron container is
needed for reminders.
"""

import asyncio
import logging
from datetime import timedelta

from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import close_old_connections, transaction
from django.db.models import Q
from django.utils import timezone
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from apps.bot.services.admin_access import admin_chat_ids
from apps.bot.services.formatting import rtl_line, service_label
from apps.vpn.models import (
    PaymentProof,
    PaymentProofKindChoices,
    SubscriptionStatusChoices,
    UserVpnSubscription,
)
from apps.vpn.services.provisioning import (
    apply_traffic_to_subscription,
    fetch_client_traffic,
    mark_panel_client_missing,
)
from apps.vpn.services.review import RenewalClientMissing, apply_queued_renewal
from apps.vpn.services.gifts import activate_gift, gift_finished, retire_gift
from apps.bot.handlers.gifts import gift_activation_payload
from apps.vpn.services.xui_client import XuiClientNotFound

logger = logging.getLogger("apps")


def _interval_seconds():
    return max(
        60,
        int(getattr(settings, "TELEGRAM_SUBSCRIPTION_MONITOR_INTERVAL_SECONDS", 900)),
    )


def _workers():
    return max(
        1,
        int(getattr(settings, "TELEGRAM_SUBSCRIPTION_MONITOR_WORKERS", 5)),
    )


def _active_subscriptions():
    close_old_connections()
    return list(
        UserVpnSubscription.objects.filter(
            hidden_at__isnull=True, panel_client_missing_at__isnull=True, is_gift=False,
        ).filter(
            Q(status=SubscriptionStatusChoices.ACTIVE)
            | (
                Q(status=SubscriptionStatusChoices.EXPIRED)
                & (Q(last_synced_at__isnull=True)
                   | Q(last_synced_at__lt=timezone.now() - timedelta(days=1)))
            )
        )
        .exclude(xui_client_email__isnull=True)
        .exclude(xui_client_email="")
        .values_list("id", "xui_client_email")
    )


def _claim_due_reminder(subscription_id):
    """Atomically reserve any due warning and return its chat/text payload.

    Two bot containers, or two ticks crossing each other, can therefore not
    send the same warning twice. A failed Telegram send releases the exact
    claim so the next interval can retry.
    """
    now = timezone.now()
    with transaction.atomic():
        subscription = (
            # ``telegram_profile`` is optional, so select_related creates a
            # LEFT OUTER JOIN. PostgreSQL cannot lock that nullable join side;
            # reserve only the subscription row that carries reminder state.
            UserVpnSubscription.objects.select_for_update(of=("self",))
            .select_related("plan", "user__telegram_profile")
            .filter(id=subscription_id, status=SubscriptionStatusChoices.ACTIVE)
            .first()
        )
        if subscription is None:
            return None

        profile = getattr(subscription.user, "telegram_profile", None)
        if profile is None:
            return None

        remaining_volume = subscription.remaining_volume_gb
        has_usable_volume = (
            subscription.is_unlimited_volume or (remaining_volume is not None and remaining_volume > 0)
        )
        expiry_due = bool(
            subscription.expires_at
            and now < subscription.expires_at <= now + timedelta(days=2)
            and has_usable_volume
            and subscription.expiry_reminder_sent_at is None
        )
        volume_due = bool(
            not subscription.is_unlimited_volume
            and remaining_volume is not None
            and 0 < remaining_volume <= 1
            and subscription.low_volume_reminder_sent_at is None
        )
        # Re-arm a sent warning once its condition no longer holds. Renewals
        # through us clear both in reset_subscription_period, but an admin can
        # also top a client up on the panel directly; without this, that
        # service would never be warned again.
        rearm = []
        if subscription.expiry_reminder_sent_at and not (
            subscription.expires_at and subscription.expires_at <= now + timedelta(days=2)
        ):
            subscription.expiry_reminder_sent_at = None
            rearm.append("expiry_reminder_sent_at")
        if subscription.low_volume_reminder_sent_at and (
            subscription.is_unlimited_volume or (remaining_volume or 0) > 1
        ):
            subscription.low_volume_reminder_sent_at = None
            rearm.append("low_volume_reminder_sent_at")
        if rearm:
            subscription.save(update_fields=[*rearm, "updated_at"])

        if not expiry_due and not volume_due:
            return None
        # Already paid for the next period - it starts on its own when this
        # one runs out, so there is nothing to remind them about.
        if subscription.payment_proofs.filter(
            kind=PaymentProofKindChoices.RENEWAL, is_approved=True, applied_at__isnull=True,
        ).exists():
            return None

        title = service_label(subscription)
        details = []
        fields = []
        if expiry_due:
            details.append(f"⏰ فقط {subscription.remaining_days} روز تا پایان سرویس باقی مانده.")
            subscription.expiry_reminder_sent_at = now
            fields.append("expiry_reminder_sent_at")
        if volume_due:
            details.append(f"📶 فقط {remaining_volume} گیگ از حجم سرویس باقی مانده.")
            subscription.low_volume_reminder_sent_at = now
            fields.append("low_volume_reminder_sent_at")

        subscription.save(update_fields=[*fields, "updated_at"])
        return {
            "chat_id": profile.telegram_user_id,
            "text": (
                "🔔 یادآوری\n"
                + rtl_line(f"سرویس: {title}") + "\n\n"
                + "\n".join(details)
                + "\n\nبرای تمدید، دکمهٔ پایین را بزن."
            ),
            "claimed_at": now,
            "fields": fields,
        }


def _release_claim(subscription_id, claimed_at, fields):
    # Do not clear a newer claim if a second process retried after this one.
    updates = {field: None for field in fields}
    UserVpnSubscription.objects.filter(
        id=subscription_id,
        **{field: claimed_at for field in fields},
    ).update(**updates)


def _apply_panel_state_and_claim(subscription_id, traffic=None, *, missing=False):
    """Apply a completed HTTP result on Django's thread-sensitive executor."""
    subscription = UserVpnSubscription.objects.get(id=subscription_id)
    if missing:
        mark_panel_client_missing(subscription)
        return None
    apply_traffic_to_subscription(subscription, traffic)
    return _claim_due_reminder(subscription_id)


# Queued renewals are checked far more often than the full sweep: between
# the period running out and the next check the customer is cut off, and
# there are only ever a handful of them.
_QUEUE_TICK_SECONDS = 60


def _queued_renewal_ids():
    close_old_connections()
    return list(
        PaymentProof.objects.filter(
            kind=PaymentProofKindChoices.RENEWAL, is_approved=True, applied_at__isnull=True,
            # A service whose client is gone can never be renewed; its paid
            # proof waits for the admins instead of being retried every tick.
            subscription__panel_client_missing_at__isnull=True, subscription__is_gift=False,
        )
        .order_by("reviewed_at")
        .values_list("id", flat=True)
    )


def _renewal_started_message(subscription_id, proof_id):
    subscription = (
        UserVpnSubscription.objects.select_related("plan", "user__telegram_profile")
        .get(id=subscription_id)
    )
    profile = getattr(subscription.user, "telegram_profile", None)
    if profile is None:
        return None
    proof = PaymentProof.objects.get(id=proof_id)
    title = service_label(subscription)
    volume = "حجم نامحدود" if proof.extra_gb == 0 else f"{proof.extra_gb} گیگ"
    return profile.telegram_user_id, (
        "✅ دوره جدید سرویست فعال شد.\n"
        + rtl_line(f"سرویس: {title}") + "\n"
        + f"{volume} / {proof.extra_days} روز از همین الان."
        + (f"\nلینک ساب: {subscription.subscription_link}" if subscription.subscription_link else "")
    )


def _renewal_stuck_notice(proof_id):
    """(chat_ids, text) for a renewal whose panel client no longer exists."""
    proof = (
        PaymentProof.objects.select_related("subscription")
        .filter(id=proof_id).first()
    )
    if proof is None:
        return None
    subscription = proof.subscription
    volume = "حجم نامحدود" if proof.extra_gb == 0 else f"{proof.extra_gb} گیگ"
    text = (
        "⚠️ تمدید در صف اعمال نشد: کلاینت این سرویس روی پنل حذف شده است.\n"
        + rtl_line(f"سرویس: {service_label(subscription)}") + "\n"
        + f"پرداخت تمدید ({volume} / {proof.extra_days} روز) اعمال نشده و سرویس لغو شد؛"
        " لطفاً دستی بررسی کن (بازگشت وجه یا سرویس جدید)."
    )
    return admin_chat_ids(), text


async def _tell_admins_renewal_is_stuck(bot, proof_id):
    notice = await sync_to_async(_renewal_stuck_notice)(proof_id)
    if notice is None:
        return
    chat_ids, text = notice
    for chat_id in chat_ids:
        try:
            await bot.send_message(chat_id=chat_id, text=text)
        except Exception:
            logger.exception("Could not tell admins about stuck renewal %s", proof_id)


async def _apply_due_renewals(bot):
    for proof_id in await sync_to_async(_queued_renewal_ids)():
        try:
            subscription = await sync_to_async(apply_queued_renewal)(proof_id)
            if subscription is None:
                continue
            logger.info("Queued renewal %s applied to service %s", proof_id, subscription.id)
            message = await sync_to_async(_renewal_started_message)(subscription.id, proof_id)
            if message is not None:
                try:
                    await bot.send_message(chat_id=message[0], text=message[1])
                except Exception:
                    # The renewal is applied; a lost "it started" note is not
                    # worth re-running anything for.
                    logger.exception("Could not tell the customer that renewal %s started", proof_id)
        except asyncio.CancelledError:
            raise
        except RenewalClientMissing:
            await _tell_admins_renewal_is_stuck(bot, proof_id)
        except Exception:
            logger.exception("Applying queued renewal %s failed; retrying next tick", proof_id)


async def _sweep_one(bot, subscription_id, client_email, semaphore):
    """Fetch remotely off the bot/ORM queue, then write the result quickly."""
    async with semaphore:
        try:
            # `thread_sensitive=False` is crucial: all normal bot handlers
            # use sync_to_async's single thread for Django. A 15-second panel
            # timeout used to occupy that same thread and make /start appear
            # frozen behind every stale service.
            traffic = await sync_to_async(
                fetch_client_traffic, thread_sensitive=False,
            )(client_email)
            reminder = await sync_to_async(_apply_panel_state_and_claim)(
                subscription_id, traffic,
            )
        except XuiClientNotFound:
            # Only an explicit null client response clears a service. A 504,
            # timeout or bad panel response remains a retryable sync failure.
            await sync_to_async(_apply_panel_state_and_claim)(
                subscription_id, missing=True,
            )
            return
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Subscription monitor failed for service %s", subscription_id)
            return

        if reminder is None:
            return
        try:
            await bot.send_message(
                chat_id=reminder["chat_id"], text=reminder["text"],
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("♻️ تمدید این سرویس", callback_data=f"sub:renew:{subscription_id}"),
                ]]),
            )
        except BaseException:
            await asyncio.shield(sync_to_async(_release_claim)(
                subscription_id, reminder["claimed_at"], reminder["fields"],
            ))
            raise


async def _sweep(bot):
    subscriptions = await sync_to_async(_active_subscriptions)()
    semaphore = asyncio.Semaphore(_workers())
    # All outbound panel calls run in a bounded worker pool. The event loop
    # remains available to getUpdates and /start while the panel is slow.
    await asyncio.gather(*(
        _sweep_one(bot, subscription_id, client_email, semaphore)
        for subscription_id, client_email in subscriptions
    ))


def _gift_ids():
    now = timezone.now()
    return list(UserVpnSubscription.objects.filter(is_gift=True).filter(
        Q(status=SubscriptionStatusChoices.PENDING_APPROVAL, updated_at__lte=now - timedelta(seconds=60))
        | Q(status__in=[SubscriptionStatusChoices.EXPIRED, SubscriptionStatusChoices.CANCELLED, SubscriptionStatusChoices.REJECTED])
        | Q(status=SubscriptionStatusChoices.ACTIVE, expires_at__lte=now)
        | Q(status=SubscriptionStatusChoices.ACTIVE, last_synced_at__isnull=True)
        | Q(status=SubscriptionStatusChoices.ACTIVE, last_synced_at__lte=now - timedelta(seconds=_interval_seconds()))
    ).values_list("id", flat=True))


def _maintain_gift(subscription_id):
    close_old_connections()
    subscription = UserVpnSubscription.objects.filter(pk=subscription_id, is_gift=True).first()
    if subscription is None:
        return None
    if subscription.status == SubscriptionStatusChoices.PENDING_APPROVAL:
        subscription, activated = activate_gift(subscription_id)
        if activated:
            profile = getattr(subscription.user, "telegram_profile", None)
            if profile:
                text, keyboard = gift_activation_payload(subscription)
                return profile.telegram_user_id, text, keyboard
        return None
    if gift_finished(subscription):
        retire_gift(subscription_id, missing=bool(subscription.panel_client_missing_at))
        return None
    if subscription.xui_client_email:
        try:
            traffic = fetch_client_traffic(subscription.xui_client_email)
        except XuiClientNotFound:
            retire_gift(subscription_id, missing=True)
            return None
        # A dashboard request could have retired the same subscription during the network call.
        with transaction.atomic():
            current = UserVpnSubscription.objects.select_for_update().filter(pk=subscription_id).first()
            if current is None:
                return None
            apply_traffic_to_subscription(current, traffic)
            if gift_finished(current):
                retire_gift(subscription_id)
    return None


async def _maintain_gifts(bot):
    ids = await sync_to_async(_gift_ids)()
    semaphore = asyncio.Semaphore(_workers())

    async def one(subscription_id):
        async with semaphore:
            try:
                result = await sync_to_async(_maintain_gift, thread_sensitive=False)(subscription_id)
                if result:
                    chat_id, text, keyboard = result
                    await bot.send_message(chat_id=chat_id, text=text, reply_markup=keyboard, disable_web_page_preview=True)
            except Exception:
                logger.exception("Gift maintenance failed for %s", subscription_id)

    await asyncio.gather(*(one(subscription_id) for subscription_id in ids))


async def run_subscription_monitor(bot):
    """
    Every minute: start queued renewals whose period has run out.
    Every TELEGRAM_SUBSCRIPTION_MONITOR_INTERVAL_SECONDS: sync all active
    services from the panel and send due reminders.
    """
    interval = _interval_seconds()
    loop = asyncio.get_running_loop()
    last_sweep = None
    while True:
        try:
            await _apply_due_renewals(bot)
            await _maintain_gifts(bot)
            if last_sweep is None or loop.time() - last_sweep >= interval:
                last_sweep = loop.time()
                await _sweep(bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Subscription monitor tick failed")
        await asyncio.sleep(_QUEUE_TICK_SECONDS)
