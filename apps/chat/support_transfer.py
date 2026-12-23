"""Retire a support account while retaining room IDs and conversation evidence."""
from django.contrib.auth import get_user_model
from django.db import transaction

from apps.chat.models import Message, MessageDelivery, MessageRead, Room, SupportSettings, UserRoomStatus
from apps.vpn.models import GiftRedemption, UserVpnSubscription

User = get_user_model()

TRANSFERRED_REFERENCES = {
    ("chat.room", "participants"),
    ("chat.message", "sender"),
    ("chat.messageread", "user"),
    ("chat.messagedelivery", "user"),
    ("chat.userroomstatus", "user"),
    ("vpn.uservpnsubscription", "user"),
    ("vpn.giftredemption", "user"),
    ("account.otpcode", "user"),  # Retired sign-in challenges may be deleted.
}


def _check_references(source):
    for relation in User._meta.related_objects:
        model = relation.related_model
        field = relation.field.name
        if (model._meta.label_lower, field) in TRANSFERRED_REFERENCES:
            continue
        if model._default_manager.filter(**{field: source}).exists():
            raise ValueError(f"Source has an unhandled reference: {model._meta.label}.{field}")


def _move_receipts(model, source, target, timestamp_fields):
    for receipt in model.objects.filter(user=source).iterator():
        existing = model.objects.filter(message_id=receipt.message_id, user=target).first()
        if existing is None:
            model.objects.filter(pk=receipt.pk).update(user=target)
            continue
        changes = {}
        for field in timestamp_fields:
            timestamps = [value for value in (getattr(receipt, field), getattr(existing, field)) if value is not None]
            if timestamps:
                changes[field] = min(timestamps)
        model.objects.filter(pk=existing.pk).update(**changes)
        receipt.delete()


@transaction.atomic
def transfer_support_account(*, source_id, target_id, username):
    if str(source_id) == str(target_id):
        raise ValueError("Source and target must be different accounts.")
    users = {str(user.pk): user for user in User.objects.select_for_update().filter(
        pk__in=[source_id, target_id],
    ).order_by("pk")}
    source = users.get(str(source_id))
    target = users.get(str(target_id))
    if source is None or target is None:
        raise ValueError("Both account IDs must exist.")
    if not target.is_active or not target.is_staff:
        raise ValueError("Target must be an active staff account.")
    if (source.username or "").casefold() != username.casefold():
        raise ValueError("Source does not own the requested username.")
    if User.objects.filter(username__iexact=username).exclude(pk__in=[source.pk, target.pk]).exists():
        raise ValueError("The requested username belongs to another account.")

    _check_references(source)
    rooms = list(Room.objects.filter(participants=source).values_list("pk", flat=True))
    list(Room.objects.select_for_update().filter(pk__in=rooms).order_by("pk").values_list("pk", flat=True))
    # Retain all original message IDs, timestamps, content, links and room IDs.
    messages = Message.objects.filter(sender=source).update(sender=target)
    _move_receipts(MessageRead, source, target, ("read_at",))
    _move_receipts(MessageDelivery, source, target, ("delivered_at", "seen_at"))

    for room in Room.objects.filter(pk__in=rooms):
        room.participants.add(target)
        room.participants.remove(source)
        if not room.is_group and not room.is_global and room.participants.count() == 1:
            # The two administrators had a private conversation with one another.
            # It remains a private history visible only to the surviving account.
            Room.objects.filter(pk=room.pk).update(is_group=True, name="Support history")

    for status in UserRoomStatus.objects.filter(user=source).select_related("last_read_message"):
        existing = UserRoomStatus.objects.filter(room_id=status.room_id, user=target).select_related("last_read_message").first()
        if existing is None:
            UserRoomStatus.objects.filter(pk=status.pk).update(user=target)
            continue
        last_read = max(
            (message for message in (status.last_read_message, existing.last_read_message) if message is not None),
            key=lambda message: message.timestamp, default=None,
        )
        unread = Message.objects.filter(room_id=status.room_id).exclude(sender=target).exclude(reads__user=target).count()
        UserRoomStatus.objects.filter(pk=existing.pk).update(
            last_read_message=last_read, unread_count=unread,
        )
        status.delete()

    # Make inherited conversations visible even if the original status row was missing.
    for room_id in rooms:
        UserRoomStatus.objects.get_or_create(user=target, room_id=room_id)

    # A historical purchase belongs to the account being consolidated; its
    # proofs, panel identifiers and service status must survive the deletion.
    subscriptions = UserVpnSubscription.objects.filter(user=source).update(user=target)
    GiftRedemption.objects.filter(user=source).update(user=target)
    User.objects.filter(pk=source.pk).update(username=None)
    User.objects.filter(pk=target.pk).update(username=username)
    SupportSettings.objects.update_or_create(pk=1, defaults={"user": target, "legacy_user_id": source.pk})
    _check_references(source)
    source.delete()
    return {"rooms": len(rooms), "messages": messages, "subscriptions": subscriptions}
