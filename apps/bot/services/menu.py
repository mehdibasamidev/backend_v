from asgiref.sync import sync_to_async
from telegram.error import TelegramError

from apps.bot.models import TelegramProfile
from apps.bot.services.keyboards import main_menu_keyboard, main_reply_keyboard
from apps.vpn.services.plan_availability import eligible_gift_plans


def _menu_state(telegram_user_id):
    profile = TelegramProfile.objects.select_related("user").filter(
        telegram_user_id=telegram_user_id,
    ).first()
    if profile is None:
        return None, False
    return profile, bool(eligible_gift_plans(profile.user))


async def inline_menu_for(telegram_user_id):
    _, has_gifts = await sync_to_async(_menu_state)(telegram_user_id)
    return main_menu_keyboard(has_gifts=has_gifts)


async def _remember_visibility(profile, visible):
    if profile is not None and profile.gift_menu_visible != visible:
        await sync_to_async(TelegramProfile.objects.filter(pk=profile.pk).update)(
            gift_menu_visible=visible,
        )


async def reply_main_menu(message, telegram_user_id, text, *, private=True):
    profile, has_gifts = await sync_to_async(_menu_state)(telegram_user_id)
    keyboard = (
        main_reply_keyboard(has_gifts=has_gifts) if private
        else main_menu_keyboard(has_gifts=has_gifts)
    )
    await message.reply_text(text, reply_markup=keyboard)
    if private:
        await _remember_visibility(profile, has_gifts)


async def refresh_gift_menu(update, context):
    """Refresh the persistent reply keyboard only when eligibility changes."""
    if (update.effective_chat is None or update.effective_chat.type != "private"
            or update.effective_user is None):
        return
    profile, has_gifts = await sync_to_async(_menu_state)(update.effective_user.id)
    if profile is None or profile.gift_menu_visible == has_gifts:
        return
    # Telegram reply keyboards require their own message, while a gift
    # announcement or activation message has an inline action instead.
    try:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="🎁 هدیه جدیدی برای دریافت داری!" if has_gifts else "منوی اصلی به‌روزرسانی شد.",
            reply_markup=main_reply_keyboard(has_gifts=has_gifts),
        )
    except TelegramError:
        return
    await _remember_visibility(profile, has_gifts)
