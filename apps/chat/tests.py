import uuid
from unittest.mock import AsyncMock

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.chat.consumers import ChatConsumer, inbox_group
from apps.chat.models import Message, MessageDelivery, MessageRead, Room, SupportSettings, UserRoomStatus
from apps.chat.support_transfer import transfer_support_account
from apps.chat.views import ChatHistoryView, StartChatView, SupportChatView
from apps.vpn.models import PaymentProof, UserVpnSubscription

User = get_user_model()


class SupportTransferTests(TestCase):
    def test_transfer_preserves_history_and_old_app_route(self):
        old = User.objects.create_user(username="Mehdi", password="old-password")
        admin = User.objects.create_user(username="mehdib", password="admin-password", is_staff=True)
        customer = User.objects.create_user(username="customer")
        room = Room.objects.create()
        room.participants.add(old, customer)
        sent = Message.objects.create(room=room, sender=old, content="support reply")
        received = Message.objects.create(room=room, sender=customer, content="request")
        read = MessageRead.objects.create(message=received, user=old)
        delivery = MessageDelivery.objects.create(message=received, user=old, delivered_at=timezone.now())
        UserRoomStatus.objects.create(user=old, room=room, last_read_message=received)
        UserRoomStatus.objects.create(user=customer, room=room, unread_count=1)
        archive = Room.objects.create()
        archive.participants.add(old, admin)
        archive_message = Message.objects.create(room=archive, sender=old, content="old admin discussion")
        UserRoomStatus.objects.create(user=old, room=archive)
        UserRoomStatus.objects.create(user=admin, room=archive)
        MessageRead.objects.create(message=archive_message, user=old)
        MessageRead.objects.create(message=archive_message, user=admin)
        subscription = UserVpnSubscription.objects.create(
            user=old, source="fixed", volume_gb=10, duration_days=30,
            max_concurrent_users=1, price=10000,
        )
        proof = PaymentProof.objects.create(subscription=subscription, receipt_text="prior payment")
        old_id = old.pk
        sent_timestamp = sent.timestamp
        result = transfer_support_account(source_id=old_id, target_id=admin.pk, username="mehdi")
        self.assertEqual(result, {"rooms": 2, "messages": 2, "subscriptions": 1})
        self.assertFalse(User.objects.filter(pk=old_id).exists())
        admin.refresh_from_db()
        self.assertEqual(admin.username, "mehdi")
        self.assertTrue(admin.check_password("admin-password"))
        self.assertTrue(admin.is_staff)
        self.assertEqual(SupportSettings.objects.get().legacy_user_id, old_id)
        self.assertSetEqual(set(room.participants.values_list("pk", flat=True)), {admin.pk, customer.pk})
        sent.refresh_from_db()
        self.assertEqual((sent.sender_id, sent.timestamp, sent.content), (admin.pk, sent_timestamp, "support reply"))
        read.refresh_from_db()
        delivery.refresh_from_db()
        self.assertEqual(read.user_id, admin.pk)
        self.assertEqual(delivery.user_id, admin.pk)
        self.assertEqual(UserRoomStatus.objects.get(user=admin, room=room).last_read_message_id, received.pk)
        self.assertEqual(MessageRead.objects.filter(message=archive_message, user=admin).count(), 1)
        archive.refresh_from_db()
        self.assertTrue(archive.is_group)
        self.assertEqual(list(archive.participants.values_list("pk", flat=True)), [admin.pk])
        self.assertTrue(archive.messages.filter(pk=archive_message.pk).exists())
        subscription.refresh_from_db()
        self.assertEqual(subscription.user_id, admin.pk)
        self.assertTrue(PaymentProof.objects.filter(pk=proof.pk, subscription=subscription).exists())

        factory = APIRequestFactory()
        for view, data in [(SupportChatView, {}), (StartChatView, {"user_id": str(old_id)})]:
            request = factory.post("/chat/", data, format="json")
            force_authenticate(request, user=customer)
            response = view.as_view()(request)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data["data"]["room_id"], str(room.pk))
            self.assertEqual(response.data["data"]["room"]["other_user"]["username"], "mehdi")


class ChatPermissionTests(TestCase):
    def setUp(self):
        self.sender = User.objects.create_user(username="sender")
        self.recipient = User.objects.create_user(username="recipient")
        self.outsider = User.objects.create_user(username="outsider")
        self.room = Room.objects.create()
        self.room.participants.add(self.sender, self.recipient)
        self.consumer = ChatConsumer()
        self.consumer.user = self.outsider
        self.consumer.is_global_only = True
        self.consumer.channel_layer = AsyncMock()
        self.consumer.send = AsyncMock()

    def test_outsider_cannot_read_or_write_room(self):
        self.assertFalse(async_to_sync(self.consumer.is_room_member)(self.room.pk))
        self.assertIsNone(async_to_sync(self.consumer.create_message)(self.room.pk, "forged"))
        self.assertIsNone(async_to_sync(self.consumer.mark_room_as_read)(self.room.pk))
        async_to_sync(self.consumer.chat_message)({"room_id": str(self.room.pk), "user_id": str(self.sender.pk)})
        self.consumer.send.assert_not_awaited()
        request = APIRequestFactory().get("/chat/history/")
        force_authenticate(request, user=self.outsider)
        self.assertEqual(ChatHistoryView.as_view()(request, self.room.pk).status_code, 400)

    def test_messages_go_only_to_room_and_participants(self):
        self.consumer.user = self.sender
        async_to_sync(self.consumer.receive)('{"room_id": "%s", "content": "hello"}' % self.room.pk)
        groups = {call.args[0] for call in self.consumer.channel_layer.group_send.await_args_list}
        self.assertSetEqual(groups, {
            "chat_" + str(self.room.pk), inbox_group(self.sender.pk), inbox_group(self.recipient.pk),
        })
        self.assertTrue(self.room.messages.filter(sender=self.sender, content="hello").exists())
        self.consumer.is_global_only = False
        self.consumer.room_id = str(uuid.uuid4())
        async_to_sync(self.consumer.receive)('{"room_id": "%s", "content": "wrong room"}' % self.room.pk)
        self.assertEqual(self.room.messages.count(), 1)
