from asgiref.sync import sync_to_async
from telegram import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup

from apps.bot.models import TelegramProfile
from apps.bot.services.formatting import activation_message
from apps.vpn.models import SubscriptionStatusChoices
from apps.vpn.services.gifts import claim_gift
from config.utils.exceptions import AppException


def gift_activation_payload(subscription):
    text = "🎁 هدیه‌ات فعال شد!\n\n" + activation_message(subscription)
    link = subscription.subscription_link
    keyboard = None
    if link and len(link.encode("utf-16-le")) // 2 <= 256:
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("📋 کپی لینک اشتراک", copy_text=CopyTextButton(link)),
        ]])
    return text, keyboard


async def submit_gift(message, profile, plan_id, request_id, code=""):
    try:
        subscription = await sync_to_async(lambda: claim_gift(
            user=profile.user, plan_id=plan_id, code=code, request_id=request_id,
        ))()
    except AppException as exc:
        await message.reply_text(f"⚠️ {exc.message}")
        return
    await sync_to_async(TelegramProfile.objects.filter(
        pk=profile.pk, awaiting_action=profile.awaiting_action,
    ).update)(awaiting_action="")
    if subscription.status == SubscriptionStatusChoices.ACTIVE:
        text, keyboard = await sync_to_async(gift_activation_payload)(subscription)
        await message.reply_text(text, reply_markup=keyboard, disable_web_page_preview=True)
    else:
        await message.reply_text("🎁 هدیه ثبت شد. پس از آماده شدن سرویس، لینک برایت ارسال می‌شود.")
