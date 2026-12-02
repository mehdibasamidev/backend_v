import logging

from asgiref.sync import sync_to_async
from telegram import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from apps.bot.services.formatting import (
    activation_message,
    client_name,
    rtl_line,
    service_label,
)
from apps.bot.services.admin_access import check_can_review
from apps.vpn.models import PaymentProof
from apps.vpn.models import PaymentProofKindChoices
from apps.vpn.services.review import approve_payment_proof, reject_payment_proof
from config.utils.exceptions import AppException

logger = logging.getLogger(__name__)

_NOT_APPLIED = "⚠️ اعمال نشد:"
# Keeps the edited caption inside Telegram's 1024 limit; proof_notifier
# leaves room for this line when it builds the caption.
_MAX_REASON_LENGTH = 200
# copy_text buttons take at most 256 UTF-16 units of text.
_COPY_TEXT_LIMIT = 256


def _stored_applied_at(proof_id):
    """The proof's applied_at as approval just saved it (the instance in
    hand still holds the value from before the review)."""
    return (
        PaymentProof.objects.filter(id=proof_id)
        .values_list("applied_at", flat=True).first()
    )


def _service_link_message(subscription):
    """
    The link of the service this approval just created or renewed, plus the
    panel client name, so an admin can open the subscription and find the
    client on the 3x-ui panel for a small check or fix.

    Sent as its own message rather than appended to the receipt: a photo
    receipt's caption has no room guaranteed for a link, and a link that
    does not fit would lose the whole result line with it.
    """
    link = subscription.subscription_link
    if not link:
        return None, None

    lines = [rtl_line("🔗 لینک ساب این سرویس"), link]
    if subscription.xui_client_email:
        lines.append(rtl_line(f"نام سرویس در پنل: {client_name(subscription.xui_client_email)}"))

    rows = [[InlineKeyboardButton("🔗 باز کردن لینک ساب", url=link)]]
    if len(link.encode("utf-16-le")) // 2 <= _COPY_TEXT_LIMIT:
        rows.append([InlineKeyboardButton("📋 کپی لینک ساب", copy_text=CopyTextButton(link))])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def _append_status(context, query, status_line, *, keep_buttons=False):
    """
    Adds the outcome under the admin's copy of the receipt. A photo
    receipt carries its text as a caption and a text-only one as the body,
    so the caption edit is tried first and the text edit is the fallback.

    A previous "not applied" line is replaced rather than stacked, so
    pressing again after fixing the cause doesn't grow the message.
    """
    reply_markup = query.message.reply_markup if keep_buttons else None
    try:
        base = (query.message.caption or "").split(f"\n\n{_NOT_APPLIED}")[0]
        await context.bot.edit_message_caption(
            chat_id=query.message.chat_id, message_id=query.message.message_id,
            caption=f"{base}\n\n{status_line}", reply_markup=reply_markup,
        )
    except Exception:
        try:
            base = (query.message.text or "").split(f"\n\n{_NOT_APPLIED}")[0]
            await context.bot.edit_message_text(
                chat_id=query.message.chat_id, message_id=query.message.message_id,
                text=f"{base}\n\n{status_line}", reply_markup=reply_markup,
            )
        except Exception:
            # e.g. "message is not modified" when the same failure repeats.
            logger.exception("Could not update the admin message for review %s", query.data)


async def review(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query

    denied = await check_can_review(
        context.bot,
        chat_id=query.message.chat_id,
        user_id=query.from_user.id,
    )
    if denied:
        await query.answer(denied, show_alert=True)
        return

    _, action, proof_id = query.data.split(":")

    def _load():
        return PaymentProof.objects.select_related("subscription", "subscription__user").get(id=proof_id)

    try:
        proof = await sync_to_async(_load)()
    except PaymentProof.DoesNotExist:
        await query.answer("این فیش دیگه وجود نداره.", show_alert=True)
        await query.edit_message_reply_markup(reply_markup=None)
        return

    # Every admin holds their own copy of this receipt, so the already-reviewed
    # path is normal, not an edge case: clear the buttons on the copy that was
    # pressed. The alert has to come before the plain answer() below - a
    # callback query can only be answered once.
    if proof.is_approved is not None:
        await query.answer("این فیش قبلاً بررسی شده.", show_alert=True)
        await query.edit_message_reply_markup(reply_markup=None)
        return

    await query.answer()

    # Read before approving: a provisioned client changes what approval
    # does (caps lifted vs. service created) and what the buyer is told.
    was_provisioned = bool(
        proof.kind == PaymentProofKindChoices.PURCHASE
        and proof.subscription.xui_client_email
        and proof.subscription.started_at
    )

    def _apply():
        if action == "approve":
            return approve_payment_proof(proof)
        return reject_payment_proof(proof)

    try:
        subscription = await sync_to_async(_apply)()
    except Exception as exc:
        # The proof is still pending (approval provisions before it marks
        # anything), so the buttons stay: fix the cause - an empty inbound
        # group, the panel being down - and press again.
        logger.exception("Could not %s payment proof %s from Telegram", action, proof_id)
        if isinstance(exc, AppException):
            reason = exc.message[:_MAX_REASON_LENGTH]
        else:
            reason = "خطای غیرمنتظره؛ لاگ سرور را بررسی کنید و دوباره امتحان کنید."
        await _append_status(context, query, f"{_NOT_APPLIED} {reason}", keep_buttons=True)
        return

    is_renewal = proof.kind == PaymentProofKindChoices.RENEWAL
    # Which of the buyer's services this was - the same "سرویس N" the bot's
    # list shows - and its link, so they never have to guess.
    label = await sync_to_async(service_label)(subscription)
    service_line = rtl_line(f"سرویس: {label}")
    link_line = (
        f"\nلینک ساب: {subscription.subscription_link}" if subscription.subscription_link else ""
    )
    buyer_keyboard = None
    buyer_text = ""
    if action == "approve":
        result_text = (
            "✅ تایید شد. سرویس از قبل فعال بود و حالا با حجم و مدت کامل ادامه می‌دهد."
            if was_provisioned else
            "✅ تایید شد و روی پنل اعمال شد."
        )
        # The buyer was already told the service is live, once, when it was
        # provisioned at submission: a second message on approval would just
        # repeat it.
        already_informed = was_provisioned or (is_renewal and proof.applied_at is not None)
        # A renewal is queued only when approval left applied_at empty; it is
        # applied now when either the submission applied it or this approval
        # just reset the panel.
        applied_at = await sync_to_async(_stored_applied_at)(proof_id) if is_renewal else None
        if is_renewal and applied_at is None:
            # Queued: the current period still has volume and days left, so
            # nothing went live at submission and this is the buyer's only
            # message about it.
            result_text = (
                "✅ تایید شد. هنوز از دوره فعلی حجم و روز مونده؛ تمدید وقتی "
                "یکی از اون‌ها تموم بشه خودکار روی پنل اعمال میشه."
            )
            amounts = (
                f"{'حجم نامحدود' if proof.extra_gb == 0 else f'{proof.extra_gb} گیگ'}"
                f" / {proof.extra_days} روز"
            )
            buyer_text = (
                "🎉 تمدیدت تایید شد!\n"
                f"{service_line}\n"
                f"دوره جدید ({amounts}) به‌محض تموم شدن حجم یا روز فعلی خودکار فعال میشه."
                " تا اون موقع از باقی‌مونده دوره فعلی استفاده کن."
                f"{link_line}"
            )
        elif not already_informed:
            # Nothing could be provisioned at submission (the panel was down,
            # or the switch is off): this is the buyer's activation message.
            buyer_text = activation_message(subscription)
            link = subscription.subscription_link
            if link and len(link.encode("utf-16-le")) // 2 <= _COPY_TEXT_LIMIT:
                buyer_keyboard = InlineKeyboardMarkup([[
                    InlineKeyboardButton("📋 کپی لینک اشتراک", copy_text=CopyTextButton(link)),
                ]])
            elif link:
                buyer_text += "\nبرای کپی، روی لینک نگه‌دار."
    else:
        result_text = "❌ رد شد."
        buyer_text = (
            "متاسفانه فیش پرداختت تایید نشد و سرویسی که فعال شده بود حذف شد.\n"
            f"{service_line}\n"
            "لطفاً با پشتیبانی در تماس باش."
            if was_provisioned else
            "متاسفانه فیش پرداختت تایید نشد.\n"
            f"{service_line}\n"
            "لطفاً با پشتیبانی در تماس باش."
        )

    await _append_status(context, query, result_text)

    if action == "approve":
        details, details_keyboard = await sync_to_async(_service_link_message)(subscription)
        if details:
            try:
                await context.bot.send_message(
                    chat_id=query.message.chat_id, text=details,
                    reply_to_message_id=query.message.message_id,
                    reply_markup=details_keyboard, disable_web_page_preview=True,
                )
            except Exception:
                # The approval stands and the buyer has the link; an admin
                # can still read it in the app's admin panel.
                logger.exception("Could not post the service link for proof %s", proof_id)

    telegram_profile = await sync_to_async(lambda: getattr(subscription.user, "telegram_profile", None))()
    if telegram_profile and buyer_text:
        await context.bot.send_message(
            chat_id=telegram_profile.telegram_user_id, text=buyer_text,
            reply_markup=buyer_keyboard, disable_web_page_preview=True,
        )
