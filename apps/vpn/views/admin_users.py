from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db.models import (
    Count, Exists, IntegerField, OuterRef, Prefetch, Q, Subquery, Sum,
)
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAdminUser
from rest_framework.views import APIView

from apps.account.models import AdminAuditLog
from apps.bot.services.broadcast import queue_broadcast
from apps.referral.models import Referral, WalletAdjustment, WalletAdjustmentSource
from apps.referral.services.rewards import wallet_balance
from apps.vpn.services.gift_cycles import parse_period, period_options
from apps.vpn.models import PaymentProof, SubscriptionStatusChoices, UserVpnSubscription
from apps.vpn.services.admin_revenue import (
    PERIODS,
    revenue_breakdown,
    revenue_report,
    user_payments,
)
from config.utils.exceptions import AppException
from config.utils.response import BadRequestResponse, SuccessResponse


def identity(user):
    telegram = getattr(user, "telegram_profile", None)
    return {
        "id": str(user.pk),
        "name": user.full_name or user.get_full_name() or (
            telegram.telegram_first_name if telegram else ""
        ),
        "username": user.username,
        "email": user.email,
        "phone": user.phone_number,
        "telegram_id": str(telegram.telegram_user_id) if telegram else None,
        "telegram_username": telegram.telegram_username if telegram else None,
        "telegram_name": telegram.telegram_first_name if telegram else None,
    }


def services(user):
    return [{
        "name": sub.label or (sub.plan.name if sub.plan else str(sub.pk)),
        "id": str(sub.pk),
        "status": sub.status,
        "active": sub.status == SubscriptionStatusChoices.ACTIVE
        and not sub.is_expired and not sub.panel_client_missing_at,
        "purchased": sub.purchase_approved,
        "link": sub.subscription_link,
        "expires_at": sub.expires_at,
        "remaining_gb": sub.remaining_volume_gb,
    } for sub in user.vpn_subscriptions.all()]


PAID_PROOFS = Q(
    vpn_subscriptions__payment_proofs__is_approved=True,
    vpn_subscriptions__payment_proofs__amount__gt=0,
)
USER_SORTS = ("total_paid", "payment_count", "cycle_paid", "cycle_count")
# Retention filters: who still has a running service, who is about to run
# out, who never paid. `active_service` is the same definition the customer
# sees - an approved subscription the panel is not missing.
USER_FILTERS = (
    "active_service", "expiring", "no_service", "paid", "unpaid", "blocked",
    "gift_candidate", "gifted_in_cycle",
)
EXPIRING_DAYS = 3


class AdminUserListView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        now = timezone.now()
        try:
            window = parse_period(
                cycle=request.query_params.get("cycle"),
                months=request.query_params.get("months"),
            )
        except AppException as error:
            return BadRequestResponse(message=error.message)
        try:
            min_payments = int(request.query_params.get("min_payments") or 0)
        except (TypeError, ValueError):
            return BadRequestResponse(message="Minimum payments must be a number.")
        if not 0 <= min_payments <= 1000:
            return BadRequestResponse(message="Minimum payments must be between 0 and 1000.")
        # Money counts only when it landed inside the selected period.
        paid_in_cycle = PAID_PROOFS & (
            Q(
                vpn_subscriptions__payment_proofs__reviewed_at__gte=window["start"],
                vpn_subscriptions__payment_proofs__reviewed_at__lt=window["end"],
            )
            | Q(
                vpn_subscriptions__payment_proofs__reviewed_at__isnull=True,
                vpn_subscriptions__payment_proofs__created_at__gte=window["start"],
                vpn_subscriptions__payment_proofs__created_at__lt=window["end"],
            )
        )
        gifts = WalletAdjustment.objects.filter(
            user=OuterRef("pk"), source=WalletAdjustmentSource.GIFT,
        )
        active_service = UserVpnSubscription.objects.filter(
            user=OuterRef("pk"),
            status=SubscriptionStatusChoices.ACTIVE,
            expires_at__gt=now,
            panel_client_missing_at__isnull=True,
        )
        users = get_user_model().objects.select_related("telegram_profile").annotate(
            total_paid=Coalesce(
                Sum("vpn_subscriptions__payment_proofs__amount", filter=PAID_PROOFS),
                Decimal("0.00"),
            ),
            payment_count=Count(
                "vpn_subscriptions__payment_proofs", filter=PAID_PROOFS, distinct=True,
            ),
            cycle_paid=Coalesce(
                Sum("vpn_subscriptions__payment_proofs__amount", filter=paid_in_cycle),
                Decimal("0.00"),
            ),
            cycle_count=Count(
                "vpn_subscriptions__payment_proofs",
                filter=paid_in_cycle, distinct=True,
            ),
            # Subqueries, not extra joins: joining gifts here would repeat
            # every payment row and inflate the money totals.
            gift_count=Coalesce(
                Subquery(
                    gifts.order_by().values("user").annotate(total=Count("pk"))
                    .values("total"),
                    output_field=IntegerField(),
                ),
                0,
            ),
            last_gift_at=Subquery(
                gifts.order_by("-created_at").values("created_at")[:1],
            ),
            gifted_in_cycle=Exists(gifts.filter(gift_cycle=window["cycle"])),
            has_active_service=Exists(active_service),
            expires_soon=Exists(
                active_service.filter(
                    expires_at__lte=now + timedelta(days=EXPIRING_DAYS),
                )
            ),
        )
        sort = request.query_params.get("sort", "").strip()
        order = request.query_params.get("order", "desc").strip()
        if sort in USER_SORTS:
            users = users.order_by(
                ("" if order == "asc" else "-") + sort, "-date_joined", "pk",
            )
        else:
            users = users.order_by("-date_joined", "pk")
        term = request.query_params.get("search", "").strip()[:150].lstrip("@")
        if term:
            match = (
                Q(full_name__icontains=term) | Q(username__icontains=term)
                | Q(email__icontains=term) | Q(phone_number__icontains=term)
                | Q(telegram_profile__telegram_username__icontains=term)
                | Q(telegram_profile__telegram_first_name__icontains=term)
            )
            if term.isascii() and term.isdigit() and len(term) <= 18:
                match |= Q(telegram_profile__telegram_user_id=int(term))
            users = users.filter(match)

        user_filter = request.query_params.get("filter", "").strip()
        conditions = {
            "active_service": Q(has_active_service=True),
            "expiring": Q(expires_soon=True),
            "no_service": Q(has_active_service=False),
            "paid": Q(payment_count__gt=0),
            "unpaid": Q(payment_count=0),
            "blocked": Q(is_active=False),
            "gift_candidate": Q(cycle_paid__gt=0, gifted_in_cycle=False, is_active=True),
            "gifted_in_cycle": Q(gifted_in_cycle=True),
        }
        if user_filter in USER_FILTERS:
            users = users.filter(conditions[user_filter])
        # "Bought every month" style audiences: 6 payments inside a 6 month
        # period, not 6 payments over their whole lifetime.
        if min_payments:
            users = users.filter(cycle_count__gte=min_payments)

        paginator = PageNumberPagination()
        paginator.page_size = 30
        page = paginator.paginate_queryset(users, request)
        items = []
        for user in page:
            row = identity(user)
            row["total_paid"] = str(user.total_paid)
            row["payment_count"] = user.payment_count
            row["has_active_service"] = user.has_active_service
            row["expires_soon"] = user.expires_soon
            row["cycle_paid"] = str(user.cycle_paid)
            row["cycle_count"] = user.cycle_count
            row["gifted_in_cycle"] = user.gifted_in_cycle
            row["gift_count"] = user.gift_count
            row["last_gift_at"] = user.last_gift_at
            items.append(row)
        return SuccessResponse(data={
            "items": items,
            "has_next": paginator.page.has_next(),
            "cycle": window["cycle"],
            "cycle_label": window["label"],
            "months": window["months"],
            "min_payments": min_payments,
            "cycles": period_options(),
        })


class AdminUserDetailView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request, user_id):
        subscriptions = UserVpnSubscription.objects.select_related("plan").annotate(
            purchase_approved=Exists(PaymentProof.objects.filter(
                subscription_id=OuterRef("pk"), kind="purchase", is_approved=True,
            )),
        ).order_by("-created_at", "pk")
        referrals = Referral.objects.select_related(
            "referred_user__telegram_profile", "code", "reward",
        ).prefetch_related(Prefetch("referred_user__vpn_subscriptions", queryset=subscriptions))
        user = get_object_or_404(
            get_user_model().objects.select_related("telegram_profile", "referral_source__referrer")
            .prefetch_related(
                Prefetch("vpn_subscriptions", queryset=subscriptions),
                Prefetch("referrals_made", queryset=referrals),
            ),
            pk=user_id,
        )
        invited = []
        for referral in user.referrals_made.all():
            reward = getattr(referral, "reward", None)
            referred_services = services(referral.referred_user)
            invited.append({
                "user": identity(referral.referred_user),
                "code": referral.code.code,
                "joined_at": referral.created_at,
                "rewarded": bool(reward or referral.is_rewarded),
                "reward_kind": reward.kind if reward else None,
                "reward_value": str(reward.value) if reward else None,
                "reward_note": referral.reward_note,
                "purchased": any(service["purchased"] for service in referred_services),
                "services": referred_services,
            })

        actions = [
            {
                "action": log.action,
                "detail": log.detail,
                "at": log.created_at,
                "admin": str(log.admin) if log.admin_id else None,
            }
            for log in AdminAuditLog.objects.select_related("admin")
            .filter(target_user=user)[:20]
        ]

        source = getattr(user, "referral_source", None)
        return SuccessResponse(data={
            **identity(user),
            "bio": user.biography,
            "admin_note": user.admin_note,
            "admin_actions": actions,
            "telegram_linked": bool(getattr(user, "telegram_profile", None)),
            "active": user.is_active,
            "staff": user.is_staff,
            "email_verified": user.is_email_verified,
            "phone_verified": user.is_phone_verified,
            "joined_at": user.date_joined,
            "last_login": user.last_login,
            "last_seen": user.last_seen,
            "referred_by": str(source.referrer) if source and source.referrer else None,
            "payments": user_payments(user),
            "wallet_balance": str(wallet_balance(user)),
            "services": services(user),
            "referrals": invited,
        })


class BroadcastSerializer(serializers.Serializer):
    request_id = serializers.UUIDField()
    message = serializers.CharField(max_length=2000)


class AdminTelegramBroadcastView(APIView):
    permission_classes = [IsAdminUser]

    def post(self, request):
        serializer = BroadcastSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        broadcast, count = queue_broadcast(
            admin=request.user, **serializer.validated_data,
        )
        return SuccessResponse(data={"id": str(broadcast.pk), "recipient_count": count})

class AdminRevenueView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        period = request.query_params.get("period", "day")
        if period not in PERIODS:
            return BadRequestResponse(message="Choose day, week, month or year.")
        return SuccessResponse(data={
            "items": revenue_report(period),
            "breakdown": revenue_breakdown(period),
        })
