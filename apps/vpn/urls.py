from django.urls import path
from apps.vpn.views.admin_users import AdminRevenueView, AdminTelegramBroadcastView, AdminUserDetailView, AdminUserListView

from apps.vpn.views.plans import VpnPlanListView, CustomPlanOptionsView, CustomPlanQuoteView
from apps.vpn.views.checkout import CheckoutQuoteView, CheckoutView, RenewSubscriptionView
from apps.vpn.views.dashboard import UserVpnSubscriptionListView, HideSubscriptionView
from apps.vpn.views.admin_actions import ReviewPaymentProofView
from apps.vpn.views.admin_user_actions import (
    AdminUserActiveView,
    AdminUserGiftView,
    AdminUserMessageView,
    AdminUserNoteView,
    AdminUserWalletView,
)
from apps.vpn.views.admin_inbounds import (
    AdminInboundListView,
    AdminInboundSyncView,
    AdminInboundGroupListCreateView,
    AdminInboundGroupDetailView,
)
from apps.vpn.views.admin_panel import (
    AdminPlanListCreateView,
    AdminPlanDetailView,
    AdminPricingConfigView,
    AdminProvisionalAccessView,
    AdminPaymentProofListView,
    AdminPendingCountView,
    AdminSubscriptionListView,
    AdminSubscriptionActionView,
)
from apps.vpn.views.payment_info import PaymentInfoView
from apps.vpn.views.receipt import PaymentReceiptView
from apps.vpn.views.subscription_configs import SubscriptionConfigsView

urlpatterns = [
    # ---------- Public / customer ----------
    path("vpn/payment-info/", PaymentInfoView.as_view(), name="vpn-payment-info"),
    path("vpn/plans/", VpnPlanListView.as_view(), name="vpn-plan-list"),
    path("vpn/plans/custom/options/", CustomPlanOptionsView.as_view(), name="vpn-custom-plan-options"),
    path("vpn/plans/custom/quote/", CustomPlanQuoteView.as_view(), name="vpn-custom-plan-quote"),

    # Single atomic step: pick a plan AND submit the receipt. There is
    # deliberately no "create order, pay later" endpoint - that only
    # produced orphan pending records for people who browsed and left.
    path("vpn/checkout/", CheckoutView.as_view(), name="vpn-checkout"),
    path("vpn/checkout/quote/", CheckoutQuoteView.as_view(), name="vpn-checkout-quote"),

    path(
        "vpn/subscriptions/<uuid:subscription_id>/renew/",
        RenewSubscriptionView.as_view(),
        name="vpn-subscription-renew",
    ),
    path(
        "vpn/subscriptions/<uuid:subscription_id>/configs/",
        SubscriptionConfigsView.as_view(),
        name="vpn-subscription-configs",
    ),
    # DELETE a finished panel service while preserving its payment history.
    path(
        "vpn/subscriptions/<uuid:subscription_id>/",
        HideSubscriptionView.as_view(),
        name="vpn-subscription-hide",
    ),
    path("vpn/subscriptions/", UserVpnSubscriptionListView.as_view(), name="vpn-subscription-list"),

    # Streams the receipt after checking the caller owns it or is staff.
    # The storage bucket itself stays private.
    path(
        "vpn/payment-proofs/<uuid:payment_proof_id>/receipt/",
        PaymentReceiptView.as_view(),
        name="vpn-payment-receipt",
    ),

    # ---------- Admin ----------
    path("vpn/admin/counts/", AdminPendingCountView.as_view(), name="vpn-admin-counts"),

    path("vpn/admin/plans/", AdminPlanListCreateView.as_view(), name="vpn-admin-plan-list"),
    path("vpn/admin/plans/<uuid:plan_id>/", AdminPlanDetailView.as_view(), name="vpn-admin-plan-detail"),

    path("vpn/admin/pricing-config/", AdminPricingConfigView.as_view(), name="vpn-admin-pricing-config"),
    path(
        "vpn/admin/provisional-access/",
        AdminProvisionalAccessView.as_view(),
        name="vpn-admin-provisional-access",
    ),

    # Mirror of the 3x-ui panel's inbounds, and the groups plans provision
    # onto. sync/ stays ahead of any parameterised inbounds/ route.
    path("vpn/admin/telegram-broadcasts/", AdminTelegramBroadcastView.as_view(), name="vpn-admin-telegram-broadcasts"),
    path("vpn/admin/revenue/", AdminRevenueView.as_view(), name="vpn-admin-revenue"),
    path("vpn/admin/users/", AdminUserListView.as_view(), name="vpn-admin-users"),
    # Group actions take no user id, so they sit before the detail routes.
    path("vpn/admin/users/gift/", AdminUserGiftView.as_view(), name="vpn-admin-users-gift"),
    # Action routes before the plain detail route so they can never be read
    # as a user id.
    path(
        "vpn/admin/users/<uuid:user_id>/wallet/",
        AdminUserWalletView.as_view(),
        name="vpn-admin-user-wallet",
    ),
    path(
        "vpn/admin/users/<uuid:user_id>/message/",
        AdminUserMessageView.as_view(),
        name="vpn-admin-user-message",
    ),
    path(
        "vpn/admin/users/<uuid:user_id>/status/",
        AdminUserActiveView.as_view(),
        name="vpn-admin-user-status",
    ),
    path(
        "vpn/admin/users/<uuid:user_id>/note/",
        AdminUserNoteView.as_view(),
        name="vpn-admin-user-note",
    ),
    path("vpn/admin/users/<uuid:user_id>/", AdminUserDetailView.as_view(), name="vpn-admin-user"),
    path("vpn/admin/inbounds/sync/", AdminInboundSyncView.as_view(), name="vpn-admin-inbound-sync"),
    path("vpn/admin/inbounds/", AdminInboundListView.as_view(), name="vpn-admin-inbound-list"),
    path(
        "vpn/admin/inbound-groups/",
        AdminInboundGroupListCreateView.as_view(),
        name="vpn-admin-inbound-group-list",
    ),
    path(
        "vpn/admin/inbound-groups/<uuid:group_id>/",
        AdminInboundGroupDetailView.as_view(),
        name="vpn-admin-inbound-group-detail",
    ),

    path("vpn/admin/payment-proofs/", AdminPaymentProofListView.as_view(), name="vpn-admin-payment-proof-list"),
    path(
        "vpn/admin/payment-proofs/<uuid:payment_proof_id>/review/",
        ReviewPaymentProofView.as_view(),
        name="vpn-review-payment-proof",
    ),

    path("vpn/admin/subscriptions/", AdminSubscriptionListView.as_view(), name="vpn-admin-subscription-list"),
    path(
        "vpn/admin/subscriptions/<uuid:subscription_id>/<str:action>/",
        AdminSubscriptionActionView.as_view(),
        name="vpn-admin-subscription-action",
    ),
]
