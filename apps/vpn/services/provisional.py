"""
Giving a paid order its service before an admin has looked at the receipt.

An admin may see the transfer an hour after the customer sent it, and a
customer who has already paid should not sit without a working VPN for
that hour. So the panel client is created at submission and the admin's
review becomes the confirmation: approving keeps the service (lifting the
optional provisonal caps), rejecting takes it back down.

The config behind this lives in ProvisionalAccessConfig, editable from the
admin panel: an on/off switch plus optional traffic and duration caps.
"""

import logging

from django.utils import timezone

from apps.vpn.models import PaymentProof, PaymentProofKindChoices, ProvisionalAccessConfig
from apps.vpn.services.provisioning import (
    activate_subscription,
    reset_subscription_period,
    subscription_period_used_up,
)
from apps.vpn.services.xui_client import ThreeXUiClient

logger = logging.getLogger("apps")


def _delete_half_made_client(subscription):
    """
    activate_subscription saves only once the panel work is done, so a
    failure part-way leaves a client on the panel that no row points at.
    Remove that one so a retry isn't refused for a duplicate email.
    """
    if subscription.xui_client_email and subscription.started_at is None:
        try:
            ThreeXUiClient().delete_client(subscription.xui_client_email)
        except Exception:
            logger.exception(
                "Could not clean up the half-created panel client %s",
                subscription.xui_client_email,
            )


def auto_apply(proof) -> bool:
    """
    Provisions (or, for a renewal whose period has run out, applies) this
    payment right away. True when the customer can use the service now.

    Never raises: a panel that is down must cost the customer a normal
    pending order, not their receipt. The admin's approval then provisions
    it later, exactly as before this feature existed.

    A renewal that still has volume and days left is left alone here - it
    is queued on approval and the monitor applies it when the period ends,
    because there is nothing to give the customer sooner.
    """
    subscription = proof.subscription
    config = ProvisionalAccessConfig.get_current()
    if not config.is_enabled:
        return False

    try:
        if proof.kind == PaymentProofKindChoices.PURCHASE:
            if subscription.xui_client_email or subscription.started_at:
                # Already provisioned (a retried request).
                return False
            activate_subscription(
                subscription,
                days_cap=config.days_cap,
                gb_cap=config.volume_gb_cap,
            )
            return True

        if proof.applied_at is not None or not subscription.xui_client_email:
            return False
        if not subscription_period_used_up(subscription):
            return False
        reset_subscription_period(subscription, proof.extra_days, proof.extra_gb)
        applied_at = timezone.now()
        PaymentProof.objects.filter(id=proof.id).update(applied_at=applied_at)
        proof.applied_at = applied_at
        return True
    except Exception:
        logger.exception(
            "Could not provision payment proof %s before review", proof.id,
        )
        if proof.kind == PaymentProofKindChoices.PURCHASE:
            _delete_half_made_client(subscription)
        return False
