from asgiref.sync import sync_to_async

from apps.bot.models import TelegramProfile
from apps.bot.services.keyboards import main_menu_keyboard, main_reply_keyboard
from apps.vpn.services.plan_availability import eligible_gift_plans


def _has_gifts(telegram_user_id):
    profile = TelegramProfile.objects.select_related("user").filter(
        telegram_user_id=telegram_user_id,
    ).first()
    return bool(profile and eligible_gift_plans(profile.user))


async def inline_menu_for(telegram_user_id):
    has_gifts = await sync_to_async(_has_gifts)(telegram_user_id)
    return main_menu_keyboard(has_gifts=has_gifts)


async def reply_main_menu(message, telegram_user_id, text, *, private=True):
    """Attach the menu to an existing reply without sending a separate notice."""
    has_gifts = await sync_to_async(_has_gifts)(telegram_user_id)
    keyboard = main_reply_keyboard if private else main_menu_keyboard
    await message.reply_text(text, reply_markup=keyboard(has_gifts=has_gifts))
