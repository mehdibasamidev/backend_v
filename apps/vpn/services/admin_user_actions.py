from apps.account.services.audit import record
from apps.bot.services.broadcast import queue_direct_message
from apps.referral.services.rewards import adjust_wallet
from config.utils.exceptions import BadRequestException


def message_user(*, user, message, admin, request_id):
    """Queue a panel message to the customer's Telegram chat and log it."""
    broadcast, queued = queue_direct_message(
        request_id=request_id, message=message, user=user, admin=admin,
    )
    record(admin, user, "telegram_message", message)
    return broadcast, queued


def set_user_active(*, user, active, admin):
    """Block or unblock a customer account. Staff cannot lock themselves out."""
    if user.pk == admin.pk:
        raise BadRequestException("You cannot change the status of your own account.")
    if user.is_active != active:
        user.is_active = active
        user.save(update_fields=["is_active"])
        record(admin, user, "unblocked" if active else "blocked", "")
    return user


def save_admin_note(*, user, note, admin):
    """Store the staff-only memo shown on the customer's panel page."""
    note = note.strip()
    if user.admin_note != note:
        user.admin_note = note
        user.save(update_fields=["admin_note"])
        record(admin, user, "note", note)
    return user


def adjust_user_wallet(*, user, amount, note, admin):
    """Apply a manual wallet credit/debit and log who did it and why."""
    adjustment = adjust_wallet(user, amount, note, admin)
    record(
        admin, user, "wallet_adjust",
        f"{adjustment.amount} {('credit' if adjustment.amount > 0 else 'debit')}"
        + (f" - {note}" if note else ""),
    )
    return adjustment
