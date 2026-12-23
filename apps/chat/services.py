from django.contrib.auth import get_user_model
from django.db import transaction

from apps.chat.models import Room, SupportSettings, UserRoomStatus
from config.utils.exceptions import BadRequestException

User = get_user_model()


def get_or_create_global_room():
    room, created = Room.objects.get_or_create(
        is_global=True,
        defaults={
            "name": "Global",
            "is_group": True,
        }
    )
    return room


def support_user():
    config = SupportSettings.objects.select_related("user").filter(pk=1).first()
    if config and config.user and config.user.is_active and config.user.is_staff:
        return config.user

    staff = list(User.objects.filter(is_active=True, is_staff=True)[:2])
    if len(staff) == 1:
        return staff[0]
    raise BadRequestException("Support is currently unavailable.")


def resolve_chat_target(user_id):
    config = SupportSettings.objects.filter(pk=1, legacy_user_id=user_id).first()
    if config is not None:
        return support_user()
    target = User.objects.filter(pk=user_id, is_active=True).first()
    if target is None:
        raise BadRequestException("User not found.")
    return target


@transaction.atomic
def open_direct_room(user, target):
    if user.pk == target.pk:
        raise BadRequestException("Cannot chat with yourself.")
    # Serialize competing room creation with accounts being transferred.
    current = {u.pk: u for u in User.objects.select_for_update().filter(
        pk__in=[user.pk, target.pk], is_active=True,
    ).order_by("pk")}
    if len(current) != 2:
        raise BadRequestException("User not found.")
    user, target = current[user.pk], current[target.pk]
    candidates = Room.objects.filter(is_group=False, is_global=False, participants=user).filter(
        participants=target,
    ).order_by("-updated_at")
    room = next((item for item in candidates if item.participants.count() == 2), None)
    if room is None:
        room = Room.objects.create(is_group=False)
        room.participants.add(user, target)

    UserRoomStatus.objects.get_or_create(user=user, room=room)
    UserRoomStatus.objects.get_or_create(user=target, room=room)
    return room, target
