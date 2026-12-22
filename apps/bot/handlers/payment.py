import uuid

from asgiref.sync import sync_to_async
from django.core.files.base import ContentFile
from django.conf import settings
from telegram import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from apps.bot.models import TelegramProfile
from apps.bot.services.formatting import activation_message, fa_decimal_amount, fa_price
from apps.referral.models import RewardKind
from apps.referral.services.rewards import wallet_balance
from apps.vpn.models import PaymentProofSourceChoices, VpnPlan
from config.utils.exceptions import AppException
from apps.vpn.services.ai_receipt import analyze_payment_receipt
from apps.vpn.services.checkout import create_paid_order, create_renewal_order
from apps.vpn.services.provisional import auto_apply
from apps.bot.handlers.referral import try_handle_referral_code
from apps.bot.handlers.gifts import submit_gift
from apps.bot.services.proof_notifier import notify_admins_of_proof
from apps.bot.services.registration import get_or_create_telegram_user


def _parse_awaiting(action: str):
    """
    'checkout:fixed:<plan_id>'            -> dict for a fixed plan
    'checkout:custom:<gb>:<days>:<users>' -> dict for a custom plan
    'renew:<subscription_id>'              -> dict for one normal renewal
    """
    parts = action.split(":")
    if parts[0] == "renew" and len(parts) == 2:
        return {"kind": "renewal", "subscription_id": parts[1]}
    if len(parts) < 3 or parts[0] != "checkout":
        return None
    if parts[1] == "fixed":
        return {"kind": "purchase", "plan_id": parts[2]}
    if parts[1] == "custom" and len(parts) == 5:
        return {
            "kind": "purchase",
            "volume_gb": int(parts[2]),
            "duration_days": int(parts[3]),
            "max_concurrent_users": int(parts[4]),
        }
    return None


async def receive_receipt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Generic photo/text handler. Only acts when the user is mid-checkout;
    otherwise this is just a normal chat message and we ignore it.

    Signup codes get first refusal: both flows read a plain text message,
    and awaiting_action holds one value at a time, so whichever handler
    runs first has to be the one that was actually asked for.
    """
    if update.message and update.message.text:
        if await try_handle_referral_code(update, context):
            return

    def _load_state():
        profile = get_or_create_telegram_user(update.effective_user)
        if profile is None:
            return None, None
        action = profile.awaiting_action or ""
        if action.startswith("gift:"):
            return profile, {"kind": "gift", "action": action}
        order = _parse_awaiting(action.split(":", 2)[2] if action.startswith("wallet:") else action)
        # A user may have opened the Yalda checkout before the upgrade.
        # Their next text is the campaign code, even if the saved state used to ask for a receipt.
        if order and order.get("plan_id") and VpnPlan.objects.filter(pk=order["plan_id"], is_gift=True).exists():
            token = uuid.uuid5(uuid.NAMESPACE_URL, f"gift-legacy:{profile.telegram_user_id}:{update.message.message_id}:{order['plan_id']}")
            action = f"gift:{order['plan_id']}:{token}"
            profile.set_awaiting_action(action)
            return profile, {"kind": "gift", "action": action}
        return profile, order

    profile, order = await sync_to_async(_load_state)()
    # Not registered: nothing to attach a receipt to, and the referral
    # handler above already replied if a code was what they owed us.
    if profile is None:
        return
    if order is None:
        return  # not checking out right now - ignore

    if order["kind"] == "gift":
        if not update.message.text:
            await update.message.reply_text("لطفاً کد هدیه را به صورت متن بفرست.")
            return
        _, plan_id, request_id = order["action"].split(":")
        await submit_gift(update.message, profile, plan_id, uuid.UUID(request_id), update.message.text)
        return

    receipt_text = ""
    file_id = None
    if update.message.photo:
        file_id = update.message.photo[-1].file_id
    elif update.message.text:
        receipt_text = update.message.text.strip()
    else:
        await update.message.reply_text("لطفاً یه عکس یا متن بفرست.")
        return

    image_bytes = None
    if file_id:
        tg_file = await context.bot.get_file(file_id)
        image_bytes = bytes(await tg_file.download_as_bytearray())

    image = ContentFile(image_bytes, name=f"{file_id}.jpg") if image_bytes else None
    await _submit(update.message, context, profile, order, image, receipt_text)


def _create_order(profile, order, image, receipt_text, quote):
    args = {
        "user": profile.user,
        "receipt_image": image,
        "receipt_text": receipt_text,
        "source": PaymentProofSourceChoices.BOT,
    }
    if quote:
        args.update(
            expected_price=quote["price"],
            expected_amount=quote["due"],
            request_id=quote["id"],
        )
    if order["kind"] == "renewal":
        _, proof = create_renewal_order(
            **args, subscription_id=order["subscription_id"], use_wallet=quote is not None,
        )
    else:
        purchase = {key: value for key, value in order.items() if key != "kind"}
        _, proof = create_paid_order(
            **args, **purchase, reward_kind=RewardKind.WALLET if quote else RewardKind.DISABLED,
        )
    profile.clear_awaiting_action()
    return proof


async def _submit(message, context, profile, order, image=None, receipt_text="", *, confirmed=False):
    quote = context.user_data.get("wallet_offer")
    if profile.awaiting_action.startswith("wallet:"):
        if not quote or profile.awaiting_action != quote["wallet_action"]:
            await message.reply_text("اعتبارسنجی مبلغ منقضی شد. لطفاً سفارش را دوباره شروع کن.")
            return
        if quote["due"] == 0 and not confirmed:
            await message.reply_text("پرداخت بانکی لازم نیست. دکمهٔ ثبت سفارش با اعتبار را بزن.")
            return
    else:
        quote = None

    try:
        proof = await sync_to_async(_create_order)(profile, order, image, receipt_text, quote)
    except AppException as exc:
        error = exc.message
        if getattr(exc, "reason", None) == "service_removed":
            error = "این سرویس از پنل حذف شده و قابل تمدید نیست."
        await message.reply_text(f"⚠️ {error}")
        return

    if proof.amount:
        try:
            await sync_to_async(analyze_payment_receipt)(proof)
        except Exception:
            pass

    # The service is ready before the admin gets to the receipt; the review
    # that follows is the confirmation, not the activation - so this is the
    # only message the buyer gets about it.
    applied = await sync_to_async(auto_apply)(proof)
    keyboard = None
    if applied:
        subscription = proof.subscription
        text = await sync_to_async(activation_message)(subscription)
        link = subscription.subscription_link
        if link and len(link.encode("utf-16-le")) // 2 <= 256:
            keyboard = InlineKeyboardMarkup([[
                InlineKeyboardButton("📋 کپی لینک اشتراک", copy_text=CopyTextButton(link)),
            ]])
    else:
        text = "سفارش ثبت شد ✅ نتیجه بعد از بررسی ادمین اعلام می‌شود."
    await message.reply_text(text, reply_markup=keyboard, disable_web_page_preview=True)
    await notify_admins_of_proof(context.bot, proof.id)


def _profile(telegram_user_id):
    return TelegramProfile.objects.select_related("user").get(telegram_user_id=telegram_user_id)


def purchase_wallet_preview(telegram_user_id, price):
    balance = available_wallet(telegram_user_id)
    credit = min(balance, price)
    if credit <= 0:
        return ""
    return (
        f"\nاعتبار قابل استفاده برای این پلن: {_toman(credit)}"
        f"\nمبلغ کارت‌به‌کارت: {_toman(price - credit)}"
    )


def available_wallet(telegram_user_id):
    profile = TelegramProfile.objects.select_related("user").filter(
        telegram_user_id=telegram_user_id, user__is_active=True,
    ).first()
    return max(wallet_balance(profile.user), 0) if profile else 0


def _toman(amount):
    return f"{fa_decimal_amount(amount)} تومان"


def _payment_display(quote, heading=""):
    text = (
        f"قیمت سرویس: {_toman(quote['price'])}\n"
        f"اعتبار قابل استفاده: {_toman(quote['balance'])}\n"
        f"اعتبار اعمال‌شده: {_toman(quote['credit'])}\n"
        f"مبلغ کارت‌به‌کارت: {_toman(quote['due'])}"
    )
    if heading:
        text = f"{heading}\n\n{text}"
    if quote["due"] == 0 and quote["credit"] > 0:
        return text + "\n\nپرداخت بانکی و فیش لازم نیست.", InlineKeyboardMarkup([[
            InlineKeyboardButton("ثبت سفارش با اعتبار", callback_data=f"pay:confirm:{quote['id'].hex}"),
        ]])

    card = str(settings.PAYMENT_CARD_NUMBER or "")
    card_digits = "".join(char for char in card if char.isdecimal())
    amount_rials = f"{quote['due'] * 10:f}"
    if "." in amount_rials:
        amount_rials = amount_rials.rstrip("0").rstrip(".")
    text += (
        f"\n\nشماره کارت: {card}\n"
        f"به نام: {settings.PAYMENT_CARD_HOLDER}\n"
        "مبلغ بالا را واریز کن و فیش یا کد پیگیری را بفرست."
    )
    buttons = []
    if card_digits:
        buttons.append(InlineKeyboardButton("کپی شماره کارت", copy_text=CopyTextButton(card_digits)))
    buttons.append(InlineKeyboardButton("کپی مبلغ به ریال", copy_text=CopyTextButton(amount_rials)))
    return text, InlineKeyboardMarkup([buttons])


async def show_payment_offer(update, context, price, text, *, automatic_wallet=False):
    """Apply wallet credit by default on new bot purchases."""
    query = update.callback_query

    def prepare():
        profile = _profile(update.effective_user.id)
        balance = max(wallet_balance(profile.user), 0)
        action = profile.awaiting_action
        request_id = uuid.uuid4()
        wallet_action = f"wallet:{request_id.hex[:12]}:{action}"
        if automatic_wallet and balance > 0 and price > 0:
            profile.set_awaiting_action(wallet_action)
        return action, balance, request_id, wallet_action

    action, balance, request_id, wallet_action = await sync_to_async(prepare)()
    credit = min(balance, price)
    keyboard = None
    quote = {
        "id": request_id,
        "action": action,
        "wallet_action": wallet_action,
        "price": price,
        "balance": balance,
        "credit": credit,
        "due": price - credit,
        "message_id": query.message.message_id,
    }
    if credit > 0:
        context.user_data["wallet_offer"] = quote
    else:
        context.user_data.pop("wallet_offer", None)
    if automatic_wallet:
        text, keyboard = _payment_display(quote, heading=text)
    elif credit > 0:
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton(f"استفاده از اعتبار ({fa_price(credit)})", callback_data=f"pay:wallet:{request_id.hex}"),
        ]])
    await query.edit_message_text(text, reply_markup=keyboard)


async def wallet_payment_callback(update, context):
    query = update.callback_query
    quote = context.user_data.get("wallet_offer")
    action, token = query.data.split(":")[1:]
    if not quote or quote["id"].hex != token or quote["message_id"] != query.message.message_id:
        await query.answer("لطفاً سفارش را دوباره شروع کن.", show_alert=True)
        return
    profile = await sync_to_async(_profile)(update.effective_user.id)
    if action == "wallet" and profile.awaiting_action == quote["action"]:
        await query.answer()
        await sync_to_async(profile.set_awaiting_action)(quote["wallet_action"])
        text, keyboard = _payment_display(quote)
        await query.edit_message_text(text, reply_markup=keyboard)
    elif action == "confirm" and profile.awaiting_action == quote["wallet_action"] and quote["due"] == 0:
        await query.answer()
        await _submit(query.message, context, profile, _parse_awaiting(quote["action"]), confirmed=True)
    else:
        await query.answer("این سفارش دیگر قابل ثبت نیست.", show_alert=True)
