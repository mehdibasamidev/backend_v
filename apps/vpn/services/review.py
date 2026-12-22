import logging

from django.db import transaction
from django.utils import timezone

from apps.referral.services.rewards import award_first_purchase, lock_purchase_referral, release_checkout_reward
from apps.vpn.models import PaymentProof, PaymentProofKindChoices
from apps.vpn.services.provisioning import (
    activate_subscription,
    complete_provisional,
    mark_panel_client_missing,
    reject_subscription,
    reset_subscription_period,
    revert_applied_renewal,
    revert_provisional_purchase,
    subscription_period_used_up,
)
from apps.vpn.services.xui_client import XuiClientNotFound
from config.utils.exceptions import BadRequestException


logger = logging.getLogger("apps")


class RenewalClientMissing(Exception):
    """A queued renewal whose panel client was deleted: it can never be
    applied, so the customer's payment needs an admin decision instead of
    the monitor retrying it every minute."""


def _lock_pending_proof(proof):
    pending = PaymentProof.objects.select_related("subscription").select_for_update(of=("self",)).filter(
        pk=proof.pk, is_approved__isnull=True,
    ).first()
    if pending is None or pending.subscription.is_gift:
        raise BadRequestException("This payment has already been reviewed or removed.")
    return pending


@transaction.atomic
def approve_payment_proof(proof, reviewed_by=None, admin_note=""):
    """
    Single place that turns an approved receipt into a real change on the
    3x-ui panel - so the Django admin action, the API endpoint, and the
    Telegram bot button all behave identically.

    A PURCHASE proof activates the subscription (creates the panel client).
    When the service was already provisioned before review
    (services/provisional.py), there is no client to create here: the caps
    of that provisional activation are lifted instead.

    A RENEWAL proof resets the client to exactly the renewed amounts - right
    away if the current period has run out (volume or days), otherwise it is
    QUEUED: approved now, applied by the bot container's monitor
    (apply_queued_renewal) the moment that period ends, so the customer
    still gets to use what they already paid for. A renewal that was
    already applied provisionally (proof.applied_at is set) is only
    approved; the panel is already right.
    """
    referral = lock_purchase_referral(proof)
    proof = _lock_pending_proof(proof)
    # The panel call comes before approval. Marking the proof approved and then
    # failing to provision would strand it: is_approved is no longer null,
    # so the review endpoint refuses to touch it again and the admin has no
    # way to retry - while the customer has paid and has nothing.
    applied_at = timezone.now()
    if proof.kind == PaymentProofKindChoices.RENEWAL:
        subscription = proof.subscription
        if proof.applied_at is not None:
            # Applied when it was submitted, because the old period was over.
            applied_at = proof.applied_at
        elif subscription_period_used_up(subscription):
            reset_subscription_period(subscription, proof.extra_days, proof.extra_gb)
        else:
            applied_at = None
    else:
        subscription = proof.subscription
        if subscription.xui_client_email and subscription.started_at:
            subscription = complete_provisional(subscription)
        else:
            subscription = activate_subscription(subscription)

    proof.is_approved = True
    proof.reviewed_by = reviewed_by
    proof.reviewed_at = timezone.now()
    proof.applied_at = applied_at
    if admin_note:
        proof.admin_note = admin_note
    proof.save(update_fields=["is_approved", "reviewed_by", "reviewed_at", "applied_at", "admin_note"])
    award_first_purchase(proof, referral)

    return subscription


def apply_queued_renewal(proof_id):
    """
    Starts a queued renewal if its subscription's current period is over.
    Returns the subscription when it was applied, None otherwise.

    Claimed with a conditional UPDATE so two bot containers (or two ticks)
    can't both reset the client; the claim is undone if the panel call
    fails, so the next tick retries.
    """
    proof = (
        PaymentProof.objects.select_related("subscription")
        .filter(id=proof_id, kind=PaymentProofKindChoices.RENEWAL, is_approved=True, applied_at__isnull=True)
        .first()
    )
    if proof is None:
        return None
    try:
        period_used_up = subscription_period_used_up(proof.subscription)
    except XuiClientNotFound:
        # Not a transient panel error: the client is gone for good. Cancel
        # the service the same way the usage sweep does and let the caller
        # tell the admins, rather than raising every single minute.
        logger.error(
            "Queued renewal %s cannot be applied: client %s is gone from the panel",
            proof.id, proof.subscription.xui_client_email,
        )
        mark_panel_client_missing(proof.subscription)
        raise RenewalClientMissing(str(proof.id)) from None
    if not period_used_up:
        return None

    claimed_at = timezone.now()
    won = PaymentProof.objects.filter(id=proof.id, applied_at__isnull=True).update(applied_at=claimed_at)
    if won != 1:
        return None
    try:
        return reset_subscription_period(proof.subscription, proof.extra_days, proof.extra_gb)
    except Exception:
        with transaction.atomic():
            PaymentProof.objects.filter(id=proof.id, applied_at=claimed_at).update(applied_at=None)
        raise


@transaction.atomic
def reject_payment_proof(proof, reviewed_by=None, admin_note=""):
    """
    Rejecting a renewal must NOT kill the subscription - the user still
    has whatever they already paid for. Only a rejected initial purchase
    marks the subscription itself as rejected.

    A service that was provisioned before review is taken back down first:
    the purchase's panel client is deleted, and a renewal that was already
    applied (proof.applied_at set) has its client switched off - its
    previous period had run out, which is why it applied at all. The panel
    call comes before the rejection is recorded, so a failure leaves the
    proof pending and the admin can press reject again.
    """
    proof = _lock_pending_proof(proof)
    proof.is_approved = False
    proof.reviewed_by = reviewed_by
    proof.reviewed_at = timezone.now()
    if admin_note:
        proof.admin_note = admin_note
    proof.save(update_fields=["is_approved", "reviewed_by", "reviewed_at", "admin_note"])
    release_checkout_reward(proof)

    if proof.kind == PaymentProofKindChoices.PURCHASE:
        subscription = proof.subscription
        if subscription.xui_client_email and subscription.started_at:
            revert_provisional_purchase(subscription)
        return reject_subscription(subscription)

    subscription = proof.subscription
    if proof.applied_at is not None:
        revert_applied_renewal(subscription)
    return subscription
