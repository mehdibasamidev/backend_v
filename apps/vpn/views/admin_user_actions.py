from decimal import Decimal

from django.contrib.auth import get_user_model
from rest_framework import serializers
from rest_framework.parsers import JSONParser
from rest_framework.permissions import IsAdminUser
from rest_framework.renderers import JSONRenderer
from rest_framework.views import APIView

from apps.referral.services.rewards import wallet_balance
from apps.vpn.services.admin_gifts import send_gifts
from apps.vpn.services.gift_cycles import RANGE_MONTHS
from apps.vpn.services.admin_user_actions import (
    adjust_user_wallet,
    message_user,
    save_admin_note,
    set_user_active,
)
from config.utils.exceptions import AppException
from config.utils.response import BadRequestResponse, NotFoundResponse, SuccessResponse


def find_user(user_id):
    return get_user_model().objects.filter(pk=user_id).first()


class WalletAdjustRequestSerializer(serializers.Serializer):
    amount = serializers.DecimalField(max_digits=12, decimal_places=2)
    note = serializers.CharField(max_length=200, required=False, allow_blank=True)


class DirectMessageRequestSerializer(serializers.Serializer):
    request_id = serializers.UUIDField()
    message = serializers.CharField(max_length=2000)


class UserActiveRequestSerializer(serializers.Serializer):
    active = serializers.BooleanField()


class AdminNoteRequestSerializer(serializers.Serializer):
    note = serializers.CharField(max_length=2000, allow_blank=True)


class GiftRequestSerializer(serializers.Serializer):
    user_ids = serializers.ListField(
        child=serializers.UUIDField(), min_length=1, max_length=200,
    )
    amount = serializers.DecimalField(
        max_digits=12, decimal_places=2, min_value=Decimal("0.01"),
    )
    cycle = serializers.CharField(max_length=16, required=False, allow_blank=True)
    months = serializers.ChoiceField(choices=RANGE_MONTHS, required=False)
    note = serializers.CharField(max_length=200, required=False, allow_blank=True)


class AdminUserWalletView(APIView):
    """Manual wallet credit/debit from the customer's admin page."""
    permission_classes = [IsAdminUser]
    renderer_classes = [JSONRenderer]
    parser_classes = [JSONParser]

    def post(self, request, user_id):
        user = find_user(user_id)
        if not user:
            return NotFoundResponse(message="User not found")
        serializer = WalletAdjustRequestSerializer(data=request.data)
        if not serializer.is_valid():
            return BadRequestResponse(errors=serializer.errors)
        try:
            adjustment = adjust_user_wallet(
                user=user,
                amount=serializer.validated_data["amount"],
                note=serializer.validated_data.get("note", "").strip(),
                admin=request.user,
            )
        except AppException as e:
            return BadRequestResponse(message=e.message)
        return SuccessResponse(
            data={
                "amount": str(adjustment.amount),
                "wallet_balance": str(wallet_balance(user)),
            },
            message="Wallet balance updated",
        )


class AdminUserGiftView(APIView):
    """Gift a wallet credit to a group of customers, one Telegram each."""
    permission_classes = [IsAdminUser]
    renderer_classes = [JSONRenderer]
    parser_classes = [JSONParser]

    def post(self, request):
        serializer = GiftRequestSerializer(data=request.data)
        if not serializer.is_valid():
            return BadRequestResponse(errors=serializer.errors)
        data = serializer.validated_data
        wanted = [str(user_id) for user_id in data["user_ids"]]
        users = {
            str(user.pk): user
            for user in get_user_model().objects.filter(pk__in=wanted)
            .select_related("telegram_profile")
        }
        missing = [user_id for user_id in wanted if user_id not in users]
        if missing:
            return BadRequestResponse(
                message="Some selected users no longer exist. Refresh the list.",
            )
        try:
            summary = send_gifts(
                users=[users[user_id] for user_id in wanted],
                amount=data["amount"],
                cycle=data.get("cycle", ""),
                months=data.get("months"),
                admin=request.user,
                note=data.get("note", ""),
            )
        except AppException as e:
            return BadRequestResponse(message=e.message)
        return SuccessResponse(data=summary, message="Gift sent")


class AdminUserMessageView(APIView):
    """
    Queues a direct Telegram message from the bot to this customer. The web
    container never talks to Telegram; the bot worker sends it.
    """
    permission_classes = [IsAdminUser]
    renderer_classes = [JSONRenderer]
    parser_classes = [JSONParser]

    def post(self, request, user_id):
        user = find_user(user_id)
        if not user:
            return NotFoundResponse(message="User not found")
        serializer = DirectMessageRequestSerializer(data=request.data)
        if not serializer.is_valid():
            return BadRequestResponse(errors=serializer.errors)
        try:
            broadcast, queued = message_user(
                user=user,
                message=serializer.validated_data["message"].strip(),
                admin=request.user,
                request_id=serializer.validated_data["request_id"],
            )
        except AppException as e:
            return BadRequestResponse(message=e.message)
        return SuccessResponse(
            data={"id": str(broadcast.pk), "queued": queued},
            message="Message queued for delivery",
        )


class AdminUserActiveView(APIView):
    """Block or unblock a customer account."""
    permission_classes = [IsAdminUser]
    renderer_classes = [JSONRenderer]
    parser_classes = [JSONParser]

    def post(self, request, user_id):
        user = find_user(user_id)
        if not user:
            return NotFoundResponse(message="User not found")
        serializer = UserActiveRequestSerializer(data=request.data)
        if not serializer.is_valid():
            return BadRequestResponse(errors=serializer.errors)
        try:
            user = set_user_active(
                user=user, active=serializer.validated_data["active"], admin=request.user,
            )
        except AppException as e:
            return BadRequestResponse(message=e.message)
        return SuccessResponse(
            data={"active": user.is_active},
            message="Account unblocked" if user.is_active else "Account blocked",
        )


class AdminUserNoteView(APIView):
    """The staff-only memo on a customer account."""
    permission_classes = [IsAdminUser]
    renderer_classes = [JSONRenderer]
    parser_classes = [JSONParser]

    def patch(self, request, user_id):
        user = find_user(user_id)
        if not user:
            return NotFoundResponse(message="User not found")
        serializer = AdminNoteRequestSerializer(data=request.data)
        if not serializer.is_valid():
            return BadRequestResponse(errors=serializer.errors)
        user = save_admin_note(
            user=user, note=serializer.validated_data["note"], admin=request.user,
        )
        return SuccessResponse(
            data={"admin_note": user.admin_note}, message="Note saved",
        )
