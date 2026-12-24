import asyncio
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from telegram.error import NetworkError
from telegram.request import HTTPXRequest

from apps.bot.models import TelegramBroadcast, TelegramProfile
from apps.bot.services.bot_app import build_application
from apps.bot.services.broadcast import _gift_delivery_payload, deliver_broadcasts, queue_due_gift_announcements
from apps.bot.services.keyboards import GIFT_BUTTON, main_reply_keyboard
from apps.bot.services.menu import _menu_state, refresh_reply_keyboard, reply_main_menu
from apps.bot.handlers.wallet import show_wallet
from apps.bot.handlers.plans import show_plan_list
from apps.vpn.models import GiftRedemption, VpnPlan
from apps.vpn.services.plan_availability import eligible_gift_plans
from apps.bot.services.polling_health import PollingRequest, wait_for_polling


class PollingHealthTests(SimpleTestCase):
    async def test_empty_success_is_healthy_but_network_failure_is_not(self):
        request = PollingRequest()
        try:
            request.last_success = 0
            with patch.object(HTTPXRequest, "post", new=AsyncMock(return_value=[])):
                self.assertEqual(await request.post("unused"), [])
            successful_at = request.last_success
            self.assertGreater(successful_at, 0)
            with patch.object(HTTPXRequest, "post", new=AsyncMock(side_effect=NetworkError("offline"))):
                with self.assertRaises(NetworkError):
                    await request.post("unused")
            self.assertEqual(request.last_success, successful_at)
        finally:
            await request.shutdown()

    async def test_stalled_poll_exits_for_container_restart(self):
        request = PollingRequest()
        try:
            request.last_success = time.monotonic() - 181
            with self.assertRaisesMessage(CommandError, "Telegram polling stopped responding"):
                await wait_for_polling(asyncio.Event(), request, check_interval=0.001)
        finally:
            await request.shutdown()

    async def test_shutdown_does_not_trigger_restart(self):
        request = PollingRequest()
        try:
            stop = asyncio.Event()
            asyncio.get_running_loop().call_soon(stop.set)
            await wait_for_polling(stop, request, check_interval=0.001)
        finally:
            await request.shutdown()

    @override_settings(TELEGRAM_BOT_TOKEN="123:test", TELEGRAM_PROXY_URL="http://127.0.0.1:8080")
    async def test_polling_builder_preserves_proxy_and_tracks_request(self):
        with patch("apps.bot.services.bot_app.PollingRequest", wraps=PollingRequest) as factory:
            application = build_application(for_polling=True)
        self.assertEqual(factory.call_args.kwargs["proxy"], "http://127.0.0.1:8080")
        request = application.bot_data["polling_request"]
        try:
            self.assertIsInstance(request, PollingRequest)
        finally:
            await request.shutdown()
            await application.bot.request.shutdown()


class GiftAnnouncementTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create(username="eligible-gift-user")
        self.recipient = TelegramProfile.objects.create(user=self.user, telegram_user_id=101)
        self.claimed = get_user_model().objects.create(username="claimed-gift-user")
        TelegramProfile.objects.create(user=self.claimed, telegram_user_id=102)
        inactive = get_user_model().objects.create(username="inactive-gift-user", is_active=False)
        TelegramProfile.objects.create(user=inactive, telegram_user_id=103)
        TelegramProfile.objects.create(telegram_user_id=104)
        self.plan = VpnPlan.objects.create(
            name="Test campaign", price=0, volume_gb=10, duration_days=3,
            is_gift=True, announce_gift=True, max_purchases_per_user=1,
            available_from=timezone.now() + timedelta(days=1),
        )
        GiftRedemption.objects.create(
            user=self.claimed, plan_key=self.plan.pk, plan_name=self.plan.name,
            activated_at=timezone.now(),
        )

    def test_scheduled_announcement_queues_once_for_eligible_recipients(self):
        queue_due_gift_announcements()
        self.assertFalse(TelegramBroadcast.objects.exists())
        self.plan.available_from = timezone.now() - timedelta(minutes=1)
        self.plan.save(update_fields=["available_from"])
        queue_due_gift_announcements()
        queue_due_gift_announcements()
        broadcast = TelegramBroadcast.objects.get(gift_plan_key=self.plan.pk)
        self.assertEqual(list(broadcast.deliveries.values_list("chat_id", flat=True)), [101])

    def test_eligibility_and_menu_change_after_claim_or_expiry(self):
        self.plan.available_from = None
        self.plan.save(update_fields=["available_from"])
        self.assertEqual(eligible_gift_plans(self.user), [self.plan])
        self.assertEqual(eligible_gift_plans(self.claimed), [])
        self.assertTrue(_menu_state(101)[1])
        keyboard = main_reply_keyboard(has_gifts=True)
        self.assertIn(GIFT_BUTTON, [button.text for row in keyboard.keyboard for button in row])
        queue_due_gift_announcements()
        self.assertIn(self.plan.name, _gift_delivery_payload(self.plan.pk, 101))
        GiftRedemption.objects.create(
            user=self.user, plan_key=self.plan.pk, plan_name=self.plan.name,
        )
        self.assertFalse(_menu_state(101)[1])
        self.assertIsNone(_gift_delivery_payload(self.plan.pk, 101))
        self.assertNotIn(GIFT_BUTTON, [button.text for row in main_reply_keyboard().keyboard for button in row])

    def test_opt_out_and_global_capacity_prevent_announcements(self):
        self.plan.available_from = None
        self.plan.announce_gift = False
        self.plan.save()
        queue_due_gift_announcements()
        self.assertFalse(TelegramBroadcast.objects.exists())
        self.plan.announce_gift = True
        self.plan.max_purchases_total = 1
        self.plan.save()
        queue_due_gift_announcements()
        self.assertFalse(TelegramBroadcast.objects.exists())
        self.assertFalse(_menu_state(101)[1])

    def test_first_plans_interaction_sends_silent_keyboard_and_retries_on_error(self):
        message = SimpleNamespace(reply_text=AsyncMock())
        update = SimpleNamespace(
            effective_chat=SimpleNamespace(id=101, type="private"),
            effective_user=SimpleNamespace(id=101, username=None, first_name="User"),
            message=message, callback_query=None,
        )
        send = AsyncMock(side_effect=[NetworkError("offline"), None])
        context = SimpleNamespace(bot=SimpleNamespace(send_message=send))
        async_to_sync(show_plan_list)(update, context)
        self.assertTrue(message.reply_text.call_args.kwargs["reply_markup"].inline_keyboard)
        async_to_sync(refresh_reply_keyboard)(update, context)
        self.recipient.refresh_from_db()
        self.assertIsNone(self.recipient.menu_has_gifts)
        async_to_sync(refresh_reply_keyboard)(update, context)
        self.assertTrue(send.call_args.kwargs["disable_notification"])
        keyboard = send.call_args.kwargs["reply_markup"]
        self.assertIs(keyboard.is_persistent, False)
        self.assertIs(keyboard.one_time_keyboard, False)
        self.recipient.refresh_from_db()
        self.assertIs(self.recipient.menu_has_gifts, False)
        async_to_sync(refresh_reply_keyboard)(update, context)
        self.assertEqual(send.await_count, 2)

    def test_keyboard_refresh_skips_groups_and_inactive_or_pending_users(self):
        send = AsyncMock()
        context = SimpleNamespace(bot=SimpleNamespace(send_message=send))
        for user_id, chat_type in [(101, "group"), (103, "private"), (104, "private")]:
            update = SimpleNamespace(
                effective_chat=SimpleNamespace(id=user_id, type=chat_type),
                effective_user=SimpleNamespace(id=user_id),
            )
            async_to_sync(refresh_reply_keyboard)(update, context)
        send.assert_not_awaited()

    def test_wallet_and_plans_only_send_the_requested_reply(self):
        message = SimpleNamespace(reply_text=AsyncMock())
        update = SimpleNamespace(
            effective_chat=SimpleNamespace(id=101, type="private"),
            effective_user=SimpleNamespace(id=101, username=None, first_name="User"),
            message=message, callback_query=None,
        )
        context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
        async_to_sync(show_wallet)(update, context)
        async_to_sync(refresh_reply_keyboard)(update, context)
        message.reply_text.assert_awaited_once()
        keyboard = message.reply_text.call_args.kwargs["reply_markup"]
        self.assertIs(keyboard.is_persistent, False)
        self.assertIs(keyboard.one_time_keyboard, False)
        message.reply_text.reset_mock()
        async_to_sync(show_plan_list)(update, context)
        async_to_sync(refresh_reply_keyboard)(update, context)
        message.reply_text.assert_awaited_once()
        self.assertTrue(message.reply_text.call_args.kwargs["reply_markup"].inline_keyboard)
        context.bot.send_message.assert_not_awaited()

    def test_delivery_has_claim_button_and_next_menu_reflects_gift_claim(self):
        self.plan.available_from = None
        self.plan.save(update_fields=["available_from"])
        bot = SimpleNamespace(send_message=AsyncMock())
        with patch("apps.bot.services.broadcast.close_old_connections"):
            async_to_sync(deliver_broadcasts)(bot)
        bot.send_message.assert_awaited_once()
        kwargs = bot.send_message.call_args.kwargs
        self.assertEqual(kwargs["chat_id"], 101)
        self.assertEqual(kwargs["reply_markup"].inline_keyboard[0][0].callback_data, f"plan:view:{self.plan.pk}")
        self.assertEqual(TelegramBroadcast.objects.get(gift_plan_key=self.plan.pk).deliveries.get().state, "sent")

        message = SimpleNamespace(reply_text=AsyncMock())
        async_to_sync(reply_main_menu)(message, 101, "Welcome")
        keyboard = message.reply_text.call_args.kwargs["reply_markup"]
        self.assertIn(GIFT_BUTTON, [button.text for row in keyboard.keyboard for button in row])
        GiftRedemption.objects.create(
            user=self.user, plan_key=self.plan.pk, plan_name=self.plan.name,
        )
        update = SimpleNamespace(
            effective_chat=SimpleNamespace(id=101, type="private"),
            effective_user=SimpleNamespace(id=101),
        )
        bot.send_message.reset_mock()
        async_to_sync(refresh_reply_keyboard)(update, SimpleNamespace(bot=bot))
        bot.send_message.assert_awaited_once()
        self.assertTrue(bot.send_message.call_args.kwargs["disable_notification"])
        keyboard = bot.send_message.call_args.kwargs["reply_markup"]
        self.assertNotIn(GIFT_BUTTON, [button.text for row in keyboard.keyboard for button in row])
