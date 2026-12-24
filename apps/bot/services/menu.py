from asgiref.sync import sync_to_async
from telegram.error import TelegramError

from apps.bot.models import TelegramProfile
from apps.bot.services.keyboards import main_menu_keyboard, main_reply_keyboard
from apps.vpn.services.plan_availability import eligible_gift_plans


def _menu_state(telegram_user_id):
    profile = TelegramProfile.objects.select_related("user").filter(
        telegram_user_id=telegram_user_id, user__is_active=True,
    ).first()
    return profile, bool(profile and eligible_gift_plans(profile.user))


async def inline_menu_for(telegram_user_id):
    _, has_gifts = await sync_to_async(_menu_state)(telegram_user_id)
    return main_menu_keyboard(has_gifts=has_gifts)


async def _remember_keyboard(profile, has_gifts):
    if profile and profile.menu_has_gifts != has_gifts:
        await sync_to_async(TelegramProfile.objects.filter(pk=profile.pk).update)(
            menu_has_gifts=has_gifts,
        )


async def reply_main_menu(message, telegram_user_id, text, *, private=True):
    profile, has_gifts = await sync_to_async(_menu_state)(telegram_user_id)
    keyboard = main_reply_keyboard if private else main_menu_keyboard
    await message.reply_text(text, reply_markup=keyboard(has_gifts=has_gifts))
    if private:
        await _remember_keyboard(profile, has_gifts)


async def refresh_reply_keyboard(update, context):
    """Inline actions need a separate message to update Telegram's reply keyboard."""
    chat = update.effective_chat
    user = update.effective_user
    if not chat or chat.type != "private" or not user or chat.id != user.id:
        return

    profile, has_gifts = await sync_to_async(_menu_state)(user.id)
    if not profile or profile.menu_has_gifts == has_gifts:
        return

    try:
        await context.bot.send_message(
            chat_id=chat.id,
            text="🎁 هدیه‌ات آماده‌ست!" if has_gifts else "منوی اصلی",
            reply_markup=main_reply_keyboard(has_gifts=has_gifts),
            disable_notification=True,
        )
    except TelegramError:
        # Leave the prior state intact so the next interaction can retry.
        return
    await _remember_keyboard(profile, has_gifts)
