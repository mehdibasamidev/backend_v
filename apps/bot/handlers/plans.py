import uuid

from apps.bot.handlers.payment import purchase_wallet_preview, show_payment_offer
from apps.bot.handlers.gifts import submit_gift
from apps.vpn.services.plan_availability import MESSAGES, eligible_gift_plans, plan_unavailable_reason
from apps.vpn.models import GiftRedemption, SubscriptionStatusChoices
from asgiref.sync import sync_to_async
from telegram import Update
from telegram.ext import ContextTypes
from apps.bot.services.formatting import fa_price, duration_label
from apps.vpn.models import VpnPlan
from apps.bot.services.registration import get_or_create_telegram_user
from apps.bot.services.keyboards import gift_list_keyboard, plans_list_keyboard, plan_detail_keyboard
from apps.bot.services.menu import inline_menu_for


async def show_plan_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Users can open the catalog directly from Telegram's command menu.
    # Use the regular registration policy, including the invite requirement.
    if update.effective_chat.type == "private":
        await sync_to_async(get_or_create_telegram_user)(update.effective_user)
    keyboard = await sync_to_async(plans_list_keyboard)()

    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.edit_message_text(
            "یکی از پلن‌های زیر رو انتخاب کن:",
            reply_markup=keyboard,
        )
    else:
        await update.message.reply_text(
            "یکی از پلن‌های زیر رو انتخاب کن:",
            reply_markup=keyboard,
        )


async def show_plan_detail(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    plan_id = query.data.split(":")[-1]

    def _get():
        plan = VpnPlan.objects.get(id=plan_id, is_active=True)
        profile = get_or_create_telegram_user(update.effective_user)
        user = profile.user if profile else None
        reason = plan_unavailable_reason(plan, user)
        if plan.is_gift and user and GiftRedemption.objects.filter(
            plan_key=plan.pk, user=user, activated_at__isnull=True,
            subscription__status=SubscriptionStatusChoices.PENDING_APPROVAL,
        ).exists():
            reason = None
        preview = "" if plan.is_gift else purchase_wallet_preview(update.effective_user.id, plan.price)
        return plan, preview, reason

    try:
        plan, wallet_preview, reason = await sync_to_async(_get)()
    except VpnPlan.DoesNotExist:
        await query.edit_message_text("این پلن دیگه موجود نیست.")
        return

    text = _plan_detail_text(plan, wallet_preview, reason)
    await query.edit_message_text(text, reply_markup=plan_detail_keyboard(
        plan.id, is_gift=plan.is_gift, available=reason is None,
    ))


def _plan_detail_text(plan, wallet_preview="", reason=None):
    users_text = "بدون محدودیت" if plan.max_concurrent_users == 0 else str(plan.max_concurrent_users)
    volume_text = "نامحدود" if plan.volume_gb == 0 else f"{plan.volume_gb} گیگ"
    text = (
        f"📦 {plan.name}\n"
        f"حجم: {volume_text}\n"
        f"مدت: {duration_label(plan.duration_days)}\n"
        f"کاربر همزمان: {users_text}\n"
        f"قیمت: {fa_price(plan.price)}{wallet_preview}"
    )
    if plan.is_gift:
        text = text.replace(f"قیمت: {fa_price(plan.price)}", "🎁 رایگان")
    if reason:
        text += f"\n\n{MESSAGES[reason]}"
    return text


async def show_gift_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query:
        await query.answer()

    def _get():
        profile = get_or_create_telegram_user(update.effective_user)
        return None if profile is None else eligible_gift_plans(profile.user)

    plans = await sync_to_async(_get)()
    if plans is None:
        text = "برای دریافت هدیه اول باید ثبت‌نام کنی. دستور /start رو بزن."
        keyboard = None
    elif not plans:
        text = "🎁 فعلاً هدیه قابل دریافت نداری."
        keyboard = await inline_menu_for(update.effective_user.id)
    elif len(plans) == 1:
        plan = plans[0]
        text = _plan_detail_text(plan)
        keyboard = plan_detail_keyboard(plan.pk, is_gift=True)
    else:
        text = "🎁 هدیه مورد نظرت رو انتخاب کن:"
        keyboard = gift_list_keyboard(plans)
    if query:
        await query.edit_message_text(text, reply_markup=keyboard)
    else:
        await update.message.reply_text(text, reply_markup=keyboard)


async def buy_plan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Does NOT create the subscription yet - it only remembers which plan the
    user picked and asks for the receipt. The order is created atomically
    once the receipt actually arrives (see handlers/payment.py), so people
    who browse and leave never produce an orphan pending record.
    """
    query = update.callback_query
    await query.answer()
    plan_id = query.data.split(":")[-1]

    def _prepare():
        profile = get_or_create_telegram_user(update.effective_user)
        # None when invite codes are required and this person hasn't given
        # one - buying is impossible without an account.
        if profile is None:
            return "unregistered"
        try:
            plan = VpnPlan.objects.get(id=plan_id, is_active=True)
        except VpnPlan.DoesNotExist:
            return None
        if plan.is_gift:
            reason = plan_unavailable_reason(plan, profile.user)
            if reason and not GiftRedemption.objects.filter(
                plan_key=plan.pk, user_id=profile.user_id, activated_at__isnull=True,
                subscription__status=SubscriptionStatusChoices.PENDING_APPROVAL,
            ).exists():
                return reason
            # A repeated callback on the same message carries the same idempotency token.
            token = uuid.uuid5(uuid.NAMESPACE_URL, f"gift:{profile.telegram_user_id}:{query.message.message_id}:{plan.id}")
            action = f"gift:{plan.id}:{token}"
            profile.set_awaiting_action(action)
            return plan, profile, token
        reason = plan_unavailable_reason(plan, profile.user)
        if reason:
            return reason
        profile.set_awaiting_action(f"checkout:fixed:{plan.id}")
        return plan, profile, None

    plan = await sync_to_async(_prepare)()
    # A sentinel rather than None: "not registered" and "plan withdrawn"
    # need different replies, and both would otherwise be None.
    if plan == "unregistered":
        await query.edit_message_text("برای خرید اول باید ثبت‌نام کنی.\nدستور /start رو بزن و کد معرفت رو وارد کن.")
        return
    if plan is None:
        await query.edit_message_text("این پلن دیگه موجود نیست.")
        return

    if isinstance(plan, str):
        await query.edit_message_text(MESSAGES[plan])
        return
    plan, profile, token = plan
    if plan.is_gift:
        if plan.gift_code.strip():
            await query.edit_message_text("🎁 برای دریافت هدیه، کد را ارسال کن.")
        else:
            await submit_gift(query.message, profile, plan.id, token)
        return
    await show_payment_offer(update, context, plan.price, f"📦 {plan.name}", automatic_wallet=True)
