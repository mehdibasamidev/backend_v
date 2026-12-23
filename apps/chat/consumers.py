import json
import uuid

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from apps.chat.models import Message, MessageRead, Room, UserRoomStatus
from apps.chat.presence import add_online_user, get_online_users, remove_online_user

User = get_user_model()
PRESENCE_GROUP = "chat_global"


def inbox_group(user_id):
    return f"chat_inbox_{user_id}"


class ChatConsumer(AsyncWebsocketConsumer):
    async def connect(self):
        self.user = self.scope["user"]
        if not self.user.is_authenticated or not self.user.is_active:
            await self.close()
            return

        self.room_id = self.scope["url_route"]["kwargs"].get("room_id")
        self.is_global_only = self.room_id == "global"
        self.room_group = None
        self.inbox_group = None
        self.presence_joined = False

        if not self.is_global_only:
            try:
                self.room_id = str(uuid.UUID(str(self.room_id)))
            except ValueError:
                await self.close()
                return
            if not await self.is_room_member(self.room_id):
                await self.close()
                return
            self.room_group = f"chat_{self.room_id}"
            await self.channel_layer.group_add(self.room_group, self.channel_name)
        else:
            self.inbox_group = inbox_group(self.user.pk)
            await self.channel_layer.group_add(self.inbox_group, self.channel_name)

        # The public group carries presence only; no chat message is published here.
        await self.channel_layer.group_add(PRESENCE_GROUP, self.channel_name)
        self.presence_joined = True
        await database_sync_to_async(add_online_user)(self.user.pk)
        await self.accept()

        if self.room_group:
            last_message = await self.mark_room_as_read(self.room_id)
            if last_message:
                await self.emit_seen_event(self.room_id, last_message)

        await self.channel_layer.group_send(PRESENCE_GROUP, {
            "type": "user_status", "user_id": str(self.user.pk), "status": "online",
        })
        online_users = await database_sync_to_async(get_online_users)()
        await self.send(text_data=json.dumps({
            "type": "initial_online_users",
            "users": [str(user_id) for user_id in online_users],
        }))

    async def disconnect(self, close_code):
        if getattr(self, "presence_joined", False):
            if self.is_global_only:
                await database_sync_to_async(remove_online_user)(self.user.pk)
                await self.update_last_seen()
                await self.channel_layer.group_send(PRESENCE_GROUP, {
                    "type": "user_status", "user_id": str(self.user.pk),
                    "status": "offline", "last_seen": timezone.now().isoformat(),
                })
            await self.channel_layer.group_discard(PRESENCE_GROUP, self.channel_name)
        if getattr(self, "room_group", None):
            await self.channel_layer.group_discard(self.room_group, self.channel_name)
        if getattr(self, "inbox_group", None):
            await self.channel_layer.group_discard(self.inbox_group, self.channel_name)

    async def receive(self, text_data):
        try:
            data = json.loads(text_data)
            if not isinstance(data, dict):
                return
            room_id = str(uuid.UUID(str(data.get("room_id"))))
        except (ValueError, TypeError):
            return
        # A room socket cannot impersonate a different conversation. Inbox
        # sockets may only act on rooms of which the authenticated user is a member.
        if not self.is_global_only and self.room_id != room_id:
            return
        if not await self.is_room_member(room_id):
            return

        message_type = data.get("type", "message")
        if message_type == "seen":
            last_message = await self.mark_room_as_read(room_id)
            if last_message:
                await self.emit_seen_event(room_id, last_message)
            return
        if message_type != "message":
            return

        content = data.get("content")
        if not isinstance(content, str) or not content.strip():
            return
        result = await self.create_message(room_id, content)
        if result is None:
            return
        message, participants, username = result
        event = {
            "type": "chat_message",
            "content": message.content,
            "username": username,
            "room_id": room_id,
            "message_id": str(message.pk),
            "user_id": str(self.user.pk),
            "timestamp": message.timestamp.isoformat(),
        }
        await self.channel_layer.group_send(f"chat_{room_id}", event)
        for participant_id in participants:
            await self.channel_layer.group_send(inbox_group(participant_id), event)

    async def chat_message(self, event):
        # Recheck membership at delivery in case an account or membership
        # was removed after the socket had connected.
        if not await self.is_room_member(event["room_id"]):
            return
        is_me = event["user_id"] == str(self.user.pk)
        await self.send(text_data=json.dumps({
            **event, "type": "message", "is_me": is_me,
        }))
        if not is_me:
            await self.emit_delivered_event(event)

    async def seen_event(self, event):
        if await self.is_room_member(event["room_id"]):
            await self.send(text_data=json.dumps({
                "type": "seen", "room_id": event["room_id"],
                "user_id": event["user_id"], "message_id": event["message_id"],
            }))

    async def emit_seen_event(self, room_id, message_id):
        await self.channel_layer.group_send(f"chat_{room_id}", {
            "type": "seen_event", "room_id": room_id,
            "user_id": str(self.user.pk), "message_id": str(message_id),
        })

    async def emit_delivered_event(self, event):
        await self.channel_layer.group_send(f"chat_{event['room_id']}", {
            "type": "delivered_event", "room_id": event["room_id"],
            "message_id": event["message_id"], "user_id": str(self.user.pk),
        })

    async def delivered_event(self, event):
        if await self.is_room_member(event["room_id"]):
            await self.send(text_data=json.dumps({
                "type": "delivered", "room_id": event["room_id"],
                "message_id": event["message_id"], "user_id": event["user_id"],
            }))

    async def user_status(self, event):
        await self.send(text_data=json.dumps({
            "type": "status", "user_id": event["user_id"],
            "status": event["status"], "last_seen": event.get("last_seen"),
        }))

    @database_sync_to_async
    def update_last_seen(self):
        User.objects.filter(pk=self.user.pk).update(last_seen=timezone.now())

    @database_sync_to_async
    def is_room_member(self, room_id):
        return Room.objects.filter(
            pk=room_id, participants__pk=self.user.pk, participants__is_active=True,
        ).exists()

    @database_sync_to_async
    @transaction.atomic
    def create_message(self, room_id, content):
        room = Room.objects.select_for_update().filter(pk=room_id).first()
        if room is None:
            return None
        sender = room.participants.filter(pk=self.user.pk, is_active=True).first()
        if sender is None:
            return None
        if room.is_global and not (sender.is_staff or sender.groups.filter(name="admin").exists()):
            return None

        message = Message.objects.create(sender=sender, room=room, content=content)
        room.save(update_fields=["updated_at"])
        participants = list(room.participants.filter(is_active=True).values_list("pk", flat=True))
        for user_id in participants:
            UserRoomStatus.objects.get_or_create(user_id=user_id, room=room)
        UserRoomStatus.objects.filter(room=room, user_id__in=participants).exclude(
            user_id=sender.pk,
        ).update(unread_count=F("unread_count") + 1)
        return message, participants, sender.username

    @database_sync_to_async
    @transaction.atomic
    def mark_room_as_read(self, room_id):
        room = Room.objects.select_for_update().filter(pk=room_id).first()
        if room is None or not room.participants.filter(pk=self.user.pk, is_active=True).exists():
            return None
        messages = room.messages.exclude(sender_id=self.user.pk)
        MessageRead.objects.bulk_create([
            MessageRead(message_id=message_id, user_id=self.user.pk)
            for message_id in messages.values_list("pk", flat=True)
        ], ignore_conflicts=True)
        last_message = room.messages.last()
        if last_message is not None:
            UserRoomStatus.objects.update_or_create(
                user_id=self.user.pk, room=room,
                defaults={"last_read_message": last_message, "unread_count": 0},
            )
        return last_message.pk if last_message is not None else None
