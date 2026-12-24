import re

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)
from apps.bot.services.formatting import fa_price, rtl_line, service_label
from apps.vpn.services.plan_availability import available_plans
# Step sizes for the custom-plan +/- steppers. GB uses the step configured in
# VpnPricingConfig (gb_step); days/users don't have a configurable step yet,
# so these are simple constants - bump them here (or add day_step/user_step
# fields to VpnPricingConfig later) if you want finer/coarser control.
DAY_STEP = 5
USER_STEP = 1


GIFT_BUTTON = "🎁 دریافت هدیه"
GIFT_MENU_ROW = (("gifts", GIFT_BUTTON, "menu:gifts", "primary"),)
REFERRAL_BUTTON = "👥 معرفی به دوستان"
# Existing persistent keyboards may still include the reward amount.
REFERRAL_BUTTON_PATTERN = rf"\A{re.escape(REFERRAL_BUTTON)}(?: \(دریافت [۰-۹٬٫]+(?: تومان|٪ تخفیف)\))?\Z"


MENU_ROWS = (
    (
        ("plans", "🛒 خرید سرویس جدید", "menu:plans", "primary"),
        ("renew", "♻️ تمدید سرویس", "menu:renew", "primary"),
    ),
    (("mycode", REFERRAL_BUTTON, "menu:referral", "primary"),),
    (("mysubs", "📲 سرویس‌های من", "menu:subscriptions", None),),
    (("wallet", "💰 اعتبار من", "menu:wallet", None),),
)


def _main_rows(has_gifts):
    return (MENU_ROWS[0], GIFT_MENU_ROW, *MENU_ROWS[1:]) if has_gifts else MENU_ROWS


def main_menu_keyboard(*, has_gifts=False):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(label, callback_data=callback, api_kwargs={"style": style} if style else None)
         for _, label, callback, style in row]
        for row in _main_rows(has_gifts)
    ])


def main_reply_keyboard(*, has_gifts=False):
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton(label, api_kwargs={"style": style} if style else None)
             for _, label, _, style in row]
            for row in _main_rows(has_gifts)
        ],
        resize_keyboard=True,
        is_persistent=False,
        one_time_keyboard=False,
    )


def subscriptions_keyboard(subscriptions, *, show_refresh=True):
    """Per-service actions; callback payloads stay below Telegram's 64-byte limit."""
    buttons = []
    for subscription in subscriptions:
        # renewal_info is attached by handlers/subscriptions.list_subscriptions.
        if subscription.renewal["available"]:
            buttons.append([
                InlineKeyboardButton(
                    rtl_line(f"تمدید {service_label(subscription)}"),
                    callback_data=f"sub:renew:{subscription.id}",
                )
            ])
    if show_refresh:
        buttons.append([InlineKeyboardButton("🔄 بروزرسانی مصرف", callback_data="sub:refresh")])
    buttons.append([InlineKeyboardButton("⬅️ برگشت", callback_data="menu:main")])
    return InlineKeyboardMarkup(buttons)


def plans_list_keyboard():
    buttons = [
        [InlineKeyboardButton(
            f"{plan.name} - " + ("🎁 رایگان" if plan.is_gift else fa_price(plan.price)),
            callback_data=f"plan:view:{plan.id}",
        )]
        for plan in available_plans()
    ]
    buttons.append([InlineKeyboardButton("🧩 پلن سفارشی", callback_data="custom:start")])
    buttons.append([InlineKeyboardButton("⬅️ برگشت", callback_data="menu:main")])
    return InlineKeyboardMarkup(buttons)


def gift_list_keyboard(plans):
    buttons = [
        [InlineKeyboardButton(plan.name, callback_data=f"plan:view:{plan.pk}")]
        for plan in plans
    ]
    buttons.append([InlineKeyboardButton("⬅️ برگشت", callback_data="menu:main")])
    return InlineKeyboardMarkup(buttons)


def plan_detail_keyboard(plan_id, *, is_gift=False, available=True):
    buttons = []
    if available:
        label = "🎁 دریافت هدیه" if is_gift else "✅ خرید این پلن"
        buttons.append([InlineKeyboardButton(label, callback_data=f"plan:buy:{plan_id}")])
    buttons.append([InlineKeyboardButton("⬅️ برگشت", callback_data="menu:gifts" if is_gift else "menu:plans")])
    return InlineKeyboardMarkup(buttons)


def _encode(gb, days, users):
    return f"{gb}:{days}:{users}"


def custom_plan_text(gb, days, users, price):
    try:
        price_line = f"قیمت: {fa_price(price)}"
    except Exception as e:
        price_line = f"⚠️ {e}"
    users_text = "بدون محدودیت" if users == 0 else str(users)
    return (
        "🧩 پلن سفارشی خودت رو بساز:\n\n"
        f"حجم: {gb} گیگ\n"
        f"مدت: {days} روز\n"
        f"کاربر همزمان: {users_text}\n\n"
        f"{price_line}"
    )


def custom_plan_keyboard(gb, days, users, config):
    def clamp(value, lo, hi):
        return max(lo, min(hi, value))

    gb_dec = clamp(gb - config.gb_step, config.min_gb, config.max_gb)
    gb_inc = clamp(gb + config.gb_step, config.min_gb, config.max_gb)
    days_dec = clamp(days - DAY_STEP, config.min_days, config.max_days)
    days_inc = clamp(days + DAY_STEP, config.min_days, config.max_days)
    users_dec = clamp(users - USER_STEP, config.min_users, config.max_users)
    users_inc = clamp(users + USER_STEP, config.min_users, config.max_users)

    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("➖", callback_data=f"cst:{_encode(gb_dec, days, users)}"),
            InlineKeyboardButton(f"حجم: {gb} گیگ", callback_data="noop"),
            InlineKeyboardButton("➕", callback_data=f"cst:{_encode(gb_inc, days, users)}"),
        ],
        [
            InlineKeyboardButton("➖", callback_data=f"cst:{_encode(gb, days_dec, users)}"),
            InlineKeyboardButton(f"مدت: {days} روز", callback_data="noop"),
            InlineKeyboardButton("➕", callback_data=f"cst:{_encode(gb, days_inc, users)}"),
        ],
        [
            InlineKeyboardButton("➖", callback_data=f"cst:{_encode(gb, days, users_dec)}"),
            InlineKeyboardButton(f"کاربر: {users}", callback_data="noop"),
            InlineKeyboardButton("➕", callback_data=f"cst:{_encode(gb, days, users_inc)}"),
        ],
        [InlineKeyboardButton("✅ ثبت و ادامه", callback_data=f"cstok:{_encode(gb, days, users)}")],
        [InlineKeyboardButton("⬅️ برگشت", callback_data="menu:main")],
    ])
