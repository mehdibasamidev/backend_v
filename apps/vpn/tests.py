from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, TestCase
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.vpn.models import InboundGroup, XuiInbound
from apps.vpn.serializers.admin import AdminVpnPlanSerializer
from apps.vpn.services.inbounds import InboundSyncError, sync_inbounds_from_panel
from apps.vpn.services.provisioning import activate_subscription
from apps.vpn.views.admin_inbounds import (
    AdminInboundGroupListCreateView,
    AdminInboundListView,
    AdminInboundSyncView,
)


class InboundSyncTests(TestCase):
    def test_sync_hides_and_detaches_missing_inbounds_but_keeps_disabled_ones(self):
        disabled = XuiInbound.objects.create(panel_id=1001)
        deleted = XuiInbound.objects.create(panel_id=1002)
        previously_missing = XuiInbound.objects.create(panel_id=1003, exists_on_panel=False)
        group = InboundGroup.objects.create(name="Test group")
        group.inbounds.add(disabled, deleted, previously_missing)

        request = APIRequestFactory().post("/")
        force_authenticate(request, user=SimpleNamespace(is_staff=True))
        with patch("apps.vpn.services.inbounds.fetch_panel_inbounds", return_value=[
            {"id": 1001, "enable": False},
        ]):
            response = AdminInboundSyncView.as_view()(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual([item["panel_id"] for item in response.data["data"]], [1001])
        self.assertFalse(response.data["data"][0]["is_enabled_on_panel"])
        self.assertEqual(list(group.inbounds.values_list("panel_id", flat=True)), [1001])
        deleted.refresh_from_db()
        self.assertFalse(deleted.exists_on_panel)

        request = APIRequestFactory().get("/")
        force_authenticate(request, user=SimpleNamespace(is_staff=True))
        response = AdminInboundListView.as_view()(request)
        self.assertEqual([item["panel_id"] for item in response.data["data"]], [1001])

        request = APIRequestFactory().get("/")
        force_authenticate(request, user=SimpleNamespace(is_staff=True))
        response = AdminInboundGroupListCreateView.as_view()(request)
        result = next(item for item in response.data["data"] if item["name"] == group.name)
        self.assertEqual(result["inbound_ids"], [1001])

    def test_incomplete_snapshot_does_not_detach_members(self):
        inbound = XuiInbound.objects.create(panel_id=1001)
        group = InboundGroup.objects.create(name="Test group")
        group.inbounds.add(inbound)
        for rows in ([], [{"id": 1002}, {"id": None}]):
            with self.subTest(rows=rows), patch(
                "apps.vpn.services.inbounds.fetch_panel_inbounds", return_value=rows,
            ):
                with self.assertRaises(InboundSyncError):
                    sync_inbounds_from_panel()
                self.assertTrue(group.inbounds.filter(pk=inbound.pk).exists())
                self.assertFalse(XuiInbound.objects.filter(panel_id=1002).exists())


class UnlimitedPlanDurationTests(SimpleTestCase):
    def test_admin_duration_accepts_zero_but_rejects_negative(self):
        field = AdminVpnPlanSerializer().fields["duration_days"]
        self.assertEqual(field.run_validation(0), 0)
        self.assertEqual(field.run_validation(30), 30)
        with self.assertRaises(ValidationError):
            field.run_validation(-1)

    def test_activation_sends_no_expiry_for_zero_and_keeps_finite_duration(self):
        for days in (0, 30):
            with self.subTest(days=days):
                subscription = SimpleNamespace(
                    duration_days=days, volume_gb=1, max_concurrent_users=1,
                    is_unlimited_volume=False, is_unlimited_users=False,
                    xui_client_email="test-client", save=Mock(),
                )
                with patch("apps.vpn.services.provisioning.ThreeXUiClient") as factory, patch(
                    "apps.vpn.services.provisioning.resolve_inbound_ids", return_value=[1],
                ):
                    factory.return_value.get_client.return_value = {"client": {"uuid": "id", "subId": "sub"}}
                    activate_subscription(subscription)
                    expiry = factory.return_value.add_client.call_args.kwargs["expiry_time_ms"]
                if days == 0:
                    self.assertEqual(expiry, 0)
                    self.assertIsNone(subscription.expires_at)
                else:
                    self.assertEqual((subscription.expires_at - subscription.started_at).days, 30)
                    self.assertGreater(expiry, 0)


class GiftPlanTests(TestCase):
    def setUp(self):
        from django.contrib.auth import get_user_model
        from apps.vpn.models import VpnPlan

        self.user = get_user_model().objects.create(username="gift-customer")
        self.plan = VpnPlan.objects.create(
            name="Gift", price=0, duration_days=4, volume_gb=10,
            is_gift=True, max_purchases_per_user=1, gift_code="یلدا",
        )

    def test_claim_limit_survives_expiry_and_removal(self):
        import uuid

        from apps.vpn.models import GiftRedemption, SubscriptionStatusChoices, UserVpnSubscription
        from apps.vpn.services.gifts import reserve_gift, retire_gift
        from apps.vpn.services.checkout import create_paid_order, renewal_info
        from config.utils.exceptions import BadRequestException

        with self.assertRaises(BadRequestException):
            reserve_gift(user=self.user, plan_id=self.plan.pk, code="wrong", request_id=uuid.uuid4())
        token = uuid.uuid4()
        subscription_id = reserve_gift(user=self.user, plan_id=self.plan.pk, code="يلدا", request_id=token)
        self.assertEqual(reserve_gift(user=self.user, plan_id=self.plan.pk, code="یلدا", request_id=token), subscription_id)
        subscription = UserVpnSubscription.objects.get(pk=subscription_id)
        self.assertFalse(renewal_info(subscription)["available"])
        self.assertFalse(subscription.payment_proofs.exists())
        UserVpnSubscription.objects.filter(pk=subscription_id).update(status=SubscriptionStatusChoices.EXPIRED)
        self.assertTrue(retire_gift(subscription_id))
        self.assertFalse(UserVpnSubscription.objects.filter(pk=subscription_id).exists())
        self.assertIsNone(GiftRedemption.objects.get(pk=token).subscription_id)
        with self.assertRaises(BadRequestException):
            reserve_gift(user=self.user, plan_id=self.plan.pk, code="یلدا", request_id=uuid.uuid4())
        with self.assertRaises(BadRequestException):
            create_paid_order(self.user, plan_id=self.plan.pk, receipt_text="یلدا")

    def test_no_code_and_global_limit(self):
        import uuid

        from django.contrib.auth import get_user_model
        from apps.vpn.services.gifts import reserve_gift
        from config.utils.exceptions import BadRequestException

        self.plan.gift_code = ""
        self.plan.max_purchases_total = 1
        self.plan.save()
        reserve_gift(user=self.user, plan_id=self.plan.pk, code="", request_id=uuid.uuid4())
        other = get_user_model().objects.create(username="other-gift-customer")
        with self.assertRaises(BadRequestException):
            reserve_gift(user=other, plan_id=self.plan.pk, code="", request_id=uuid.uuid4())

    def test_legacy_zero_value_orders_are_counted_without_recreation(self):
        import uuid
        from django.utils import timezone

        from apps.vpn.models import GiftRedemption, PaymentProof, UserVpnSubscription
        from apps.vpn.services.gifts import import_legacy_gifts, reserve_gift
        from config.utils.exceptions import BadRequestException

        subscription = UserVpnSubscription.objects.create(
            user=self.user, plan=self.plan, source="fixed", status="active",
            price=0, volume_gb=10, duration_days=4, max_concurrent_users=0,
            started_at=timezone.now(), subscription_link="https://example.test/sub",
        )
        PaymentProof.objects.create(subscription=subscription, amount=0, receipt_text="یلدا")
        import_legacy_gifts(self.plan)
        import_legacy_gifts(self.plan)
        subscription.refresh_from_db()
        self.assertTrue(subscription.is_gift)
        self.assertEqual(subscription.subscription_link, "https://example.test/sub")
        self.assertEqual(GiftRedemption.objects.filter(plan_key=self.plan.pk, user=self.user).count(), 1)
        self.assertTrue(subscription.payment_proofs.get().is_approved)
        with self.assertRaises(BadRequestException):
            reserve_gift(user=self.user, plan_id=self.plan.pk, code="یلدا", request_id=uuid.uuid4())

    def test_activation_retries_the_same_panel_client_after_timeout(self):
        import uuid

        import requests
        from django.utils import timezone

        from apps.vpn.models import GiftRedemption, UserVpnSubscription
        from apps.vpn.services.gifts import activate_gift, reserve_gift
        from apps.vpn.services.xui_client import XuiClientNotFound

        subscription_id = reserve_gift(user=self.user, plan_id=self.plan.pk, code="یلدا", request_id=uuid.uuid4())
        panel = Mock()
        panel.get_client.side_effect = XuiClientNotFound("missing")
        panel.add_client.side_effect = requests.Timeout("answer lost")
        with patch("apps.vpn.services.gifts.generate_xui_client_email", return_value="gift-customer-1234"), patch(
            "apps.vpn.services.gifts.ThreeXUiClient", return_value=panel,
        ), patch("apps.vpn.services.provisioning.ThreeXUiClient", return_value=panel), patch(
            "apps.vpn.services.provisioning.resolve_inbound_ids", return_value=[1],
        ):
            with self.assertLogs("apps", level="ERROR"):
                subscription, activated = activate_gift(subscription_id)
            self.assertFalse(activated)
            self.assertEqual(subscription.xui_client_email, "gift-customer-1234")
            expiry = panel.add_client.call_args.kwargs["expiry_time_ms"]
            panel.get_client.side_effect = None
            panel.get_client.return_value = {"client": {"uuid": "uuid", "subId": "sub", "expiryTime": expiry}}
            subscription, activated = activate_gift(subscription_id)
        self.assertTrue(activated)
        panel.add_client.assert_called_once()
        self.assertEqual(subscription.status, "active")
        self.assertIsNotNone(GiftRedemption.objects.get(subscription=subscription).activated_at)
        self.assertEqual(UserVpnSubscription.objects.filter(pk=subscription_id).count(), 1)
        self.assertGreater(subscription.expires_at, timezone.now())
