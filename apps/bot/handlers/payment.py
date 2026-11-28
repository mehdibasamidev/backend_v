import uuid

from asgiref.sync import sync_to_async
from django.core.files.base import ContentFile
from django.conf import settings
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from apps.bot.models import TelegramProfile
from apps.bot.services.formatting import fa_price
from apps.referral.models import RewardKind
from apps.referral.services.rewards import quote_checkout_rewards
from apps.vpn.models import PaymentProofSourceChoices
from config.utils.exceptions import AppException
from apps.vpn.services.ai_receipt import analyze_payment_receipt
from apps.vpn.services.checkout import create_paid_order, create_renewal_order
from apps.bot.handlers.referral import try_handle_referral_code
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
        order = _parse_awaiting(action.split(":", 2)[2] if action.startswith("wallet:") else action)
        return profile, order

    profile, order = await sync_to_async(_load_state)()
    # Not registered: nothing to attach a receipt to, and the referral
    # handler above already replied if a code was what they owed us.
    if profile is None:
        return
    if order is None:
        return  # not checking out right now - ignore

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
    await message.reply_text("سفارش ثبت شد ✅ نتیجه بعد از بررسی ادمین اعلام می‌شود.")
    await notify_admins_of_proof(context.bot, proof.id)


def _profile(telegram_user_id):
    return TelegramProfile.objects.select_related("user").get(telegram_user_id=telegram_user_id)


async def show_payment_offer(update, context, price, text):
    """Keep the bank transfer option and offer wallet credit when available."""
    query = update.callback_query

    def prepare():
        profile = _profile(update.effective_user.id)
        credit = quote_checkout_rewards(profile.user, price)[0]
        return profile.awaiting_action, credit

    action, credit = await sync_to_async(prepare)()
    keyboard = None
    if credit > 0:
        request_id = uuid.uuid4()
        context.user_data["wallet_offer"] = {
            "id": request_id,
            "action": action,
            "wallet_action": f"wallet:{request_id.hex[:12]}:{action}",
            "price": price,
            "credit": credit,
            "due": price - credit,
            "message_id": query.message.message_id,
        }
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton(f"استفاده از اعتبار ({fa_price(credit)})", callback_data=f"pay:wallet:{request_id.hex}"),
        ]])
    else:
        context.user_data.pop("wallet_offer", None)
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
        text = (
            f"قیمت: {fa_price(quote['price'])}\n"
            f"اعتبار مورد استفاده: {fa_price(quote['credit'])}\n"
            f"مبلغ پرداخت بانکی: {fa_price(quote['due'])}"
        )
        keyboard = None
        if quote["due"] == 0:
            keyboard = InlineKeyboardMarkup([[
                InlineKeyboardButton("ثبت سفارش با اعتبار", callback_data=f"pay:confirm:{token}"),
            ]])
            text += "\n\nپرداخت بانکی و فیش لازم نیست."
        else:
            text += (
                f"\n\nشماره کارت: {settings.PAYMENT_CARD_NUMBER}\n"
                f"به نام: {settings.PAYMENT_CARD_HOLDER}\n"
                "فقط مبلغ پرداخت بانکی را واریز کن و فیش یا کد پیگیری را بفرست."
            )
        await query.edit_message_text(text, reply_markup=keyboard)
    elif action == "confirm" and profile.awaiting_action == quote["wallet_action"] and quote["due"] == 0:
        await query.answer()
        await _submit(query.message, context, profile, _parse_awaiting(quote["action"]), confirmed=True)
    else:
        await query.answer("این سفارش دیگر قابل ثبت نیست.", show_alert=True)
