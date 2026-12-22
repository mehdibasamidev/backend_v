import math
import os
import uuid
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils import timezone

from config.utils.exceptions import AppException
from config.utils.storages import PrivateMediaStorage


class PlanSourceChoices(models.TextChoices):
    FIXED = "fixed", "Fixed Plan"
    CUSTOM = "custom", "Custom Plan"


class SubscriptionStatusChoices(models.TextChoices):
    # Orders are only ever created once a receipt has been submitted, so
    # PENDING_APPROVAL is the entry state - there is no "created but
    # unpaid" phase any more.
    PENDING_APPROVAL = "pending_approval", "Pending Admin Approval"
    ACTIVE = "active", "Active"
    EXPIRED = "expired", "Expired"
    REJECTED = "rejected", "Rejected"
    CANCELLED = "cancelled", "Cancelled"


class XuiInbound(models.Model):
    """
    Local mirror of one inbound on the 3x-ui panel, refreshed by
    services.inbounds.sync_inbounds_from_panel(). It exists so plans can
    point at named groups of servers instead of raw panel ids.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    panel_id = models.PositiveIntegerField(unique=True, help_text="The inbound's id on the 3x-ui panel")
    remark = models.CharField(max_length=200, blank=True)
    protocol = models.CharField(max_length=32, blank=True)
    port = models.PositiveIntegerField(null=True, blank=True)
    is_enabled_on_panel = models.BooleanField(default=True)
    # Keep mirror rows for diagnostics after removing their group memberships.
    exists_on_panel = models.BooleanField(
        default=True,
        help_text="False when the latest sync did not return this inbound",
    )
    last_synced_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["panel_id"]
        verbose_name = "3x-ui inbound"

    def __str__(self):
        label = f"#{self.panel_id} {self.remark or '(no remark)'}"
        return label if self.exists_on_panel else f"{label} [missing on panel]"


class InboundGroup(models.Model):
    """
    A named set of panel inbounds a new client is created on, e.g.
    "Europe". Exactly one group is the default: custom plans, and fixed
    plans without a group of their own, provision onto it.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=100, unique=True)
    inbounds = models.ManyToManyField(XuiInbound, related_name="groups", blank=True)
    is_default = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-is_default", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["is_default"],
                condition=Q(is_default=True),
                name="vpn_single_default_inbound_group",
            ),
        ]

    def __str__(self):
        return f"{self.name} (default)" if self.is_default else self.name

    @classmethod
    def get_default(cls):
        group = cls.objects.filter(is_default=True).first()
        if group is None:
            raise AppException(
                "No default inbound group is set. Mark one group as the default "
                "in the admin panel (Inbounds tab) and approve again."
            )
        return group


class VpnPlan(models.Model):
    """
    Admin-defined fixed plan, e.g. "30GB / 30 Days / 2 concurrent users".
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    volume_gb = models.PositiveIntegerField(help_text="Total traffic volume in GB")
    duration_days = models.PositiveIntegerField(help_text="Total validity in days")
    max_concurrent_users = models.PositiveIntegerField(default=1)
    price = models.DecimalField(max_digits=12, decimal_places=2)
    is_active = models.BooleanField(default=True)
    is_featured = models.BooleanField(default=False)
    is_gift = models.BooleanField(default=False)
    announce_gift = models.BooleanField(default=False, help_text="Notify eligible Telegram users once the gift becomes available.")
    gift_code = models.CharField(max_length=80, blank=True)
    max_purchases_per_user = models.PositiveIntegerField(default=0, help_text="0 = unlimited; gifts require a limit.")
    max_purchases_total = models.PositiveIntegerField(default=0, help_text="0 = unlimited.")
    available_from = models.DateTimeField(null=True, blank=True)
    available_until = models.DateTimeField(null=True, blank=True)
    order = models.PositiveIntegerField(default=0, help_text="Display order")
    inbound_group = models.ForeignKey(
        InboundGroup,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="plans",
        help_text="Inbounds a purchase of this plan is created on. Empty = the default group.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["order", "price"]

    def __str__(self):
        return f"{self.name} ({self.volume_gb}GB/{self.duration_days}d)"

    def clean(self):
        super().clean()
        errors = {}
        if self.price is not None and self.price < 0:
            errors["price"] = "Price must be non-negative."
        if self.is_gift:
            if self.price != 0:
                errors["price"] = "Gift plans must be free."
            if not self.max_purchases_per_user:
                errors["max_purchases_per_user"] = "Set a per-user limit for gift plans."
            if not self.duration_days and not self.volume_gb:
                errors["duration_days"] = "A gift must have a time or volume limit."
        else:
            if self.gift_code.strip():
                errors["gift_code"] = "A gift code requires a gift plan."
            if self.announce_gift:
                errors["announce_gift"] = "Gift announcements require a gift plan."
        if self.available_from and self.available_until and self.available_from >= self.available_until:
            errors["available_until"] = "The end must be after the start."
        if errors:
            raise ValidationError(errors)

    @property
    def is_unlimited_volume(self):
        # Convention shared with the 3x-ui panel: volume_gb == 0 means "no cap".
        return self.volume_gb == 0

    @property
    def is_unlimited_users(self):
        # Convention shared with the 3x-ui panel: max_concurrent_users == 0 means "no cap".
        return self.max_concurrent_users == 0


class VpnPricingConfig(models.Model):
    """
    Server-side pricing rules used to price CUSTOM (user-built) plans.
    Only one row should have is_active=True at a time; use get_active().
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    price_per_gb = models.DecimalField(max_digits=10, decimal_places=2)
    price_per_extra_days = models.DecimalField(
        max_digits=10, decimal_places=2,
        help_text="Charged only for days beyond free_days",
    )
    price_per_extra_user = models.DecimalField(
        max_digits=10, decimal_places=2,
        help_text="Price for each concurrent user beyond the first",
    )
    base_price = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    free_days = models.PositiveIntegerField(
        default=30,
        help_text="First N days of a custom plan's duration are free; only days beyond this are billed",
    )

    min_gb = models.PositiveIntegerField(default=10)
    max_gb = models.PositiveIntegerField(default=1000)
    gb_step = models.PositiveIntegerField(default=10)

    min_days = models.PositiveIntegerField(default=7)
    max_days = models.PositiveIntegerField(default=365)

    min_users = models.PositiveIntegerField(default=1)
    max_users = models.PositiveIntegerField(default=5)

    is_active = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "VPN Pricing Config"
        verbose_name_plural = "VPN Pricing Config"

    def __str__(self):
        return f"Pricing config (active={self.is_active})"

    @classmethod
    def get_active(cls):
        config = cls.objects.filter(is_active=True).first()
        if not config:
            raise ValueError("No active VpnPricingConfig found. Please configure pricing in admin.")
        return config


class ProvisionalAccessConfig(models.Model):
    """
    Whether a paid order is provisioned before an admin reviews the receipt,
    and how much it may use until that review.

    Defaults grant the full service: waiting for a human to look at the
    transfer is dead time for a customer who has already paid. The caps let
    an admin shrink that window while travelling, and is_enabled turns the
    whole behaviour off without a deploy.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    is_enabled = models.BooleanField(
        default=True,
        help_text="Provision a service as soon as its receipt is submitted, before review.",
    )
    volume_gb_cap = models.PositiveIntegerField(
        default=0,
        help_text="Until review, new services get at most this much traffic. 0 = the plan's full volume.",
    )
    days_cap = models.PositiveIntegerField(
        default=0,
        help_text="Until review, new services last at most this many days. 0 = the plan's full duration.",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Provisional access config"
        verbose_name_plural = "Provisional access config"

    def __str__(self):
        state = "enabled" if self.is_enabled else "disabled"
        return f"Provisional access ({state}, {self.volume_gb_cap}GB / {self.days_cap}d cap)"

    @classmethod
    def get_current(cls):
        """
        The single config row, created with the full-access defaults the
        first time it is asked for - so a fresh deploy works without setup.
        """
        config = cls.objects.order_by("updated_at").first()
        if config is None:
            config = cls.objects.create()
        return config


class UserVpnSubscription(models.Model):
    """
    A single purchased/activated VPN service instance owned by a user.
    A user can own many of these at once (one for himself, one for a friend, etc.).
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="vpn_subscriptions",
    )
    label = models.CharField(
        max_length=100, blank=True,
        help_text="Optional user-given name, e.g. 'For my brother'",
    )

    source = models.CharField(max_length=10, choices=PlanSourceChoices.choices)
    plan = models.ForeignKey(
        VpnPlan, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="subscriptions",
    )

    is_gift = models.BooleanField(default=False, editable=False)

    # Snapshot values copied at purchase time, so later plan/price edits
    # never affect subscriptions that were already purchased.
    volume_gb = models.PositiveIntegerField()
    # What was bought, in whole GB - never touched by panel syncs. volume_gb
    # follows the panel (an admin may change a client there), so a custom
    # service's renewal is priced from this instead; for a fixed plan the
    # renewal follows the plan's CURRENT definition. 0 = unlimited.
    purchased_volume_gb = models.PositiveIntegerField(null=True, blank=True)
    duration_days = models.PositiveIntegerField()
    max_concurrent_users = models.PositiveIntegerField()
    price = models.DecimalField(max_digits=12, decimal_places=2)

    status = models.CharField(
        max_length=20,
        choices=SubscriptionStatusChoices.choices,
        default=SubscriptionStatusChoices.PENDING_APPROVAL,
    )

    # Usage bookkeeping (synced from the 3x-ui panel)
    used_traffic_bytes = models.BigIntegerField(default=0)
    # The panel's exact quota in bytes (0 = unlimited). volume_gb holds whole
    # GB only, and a renewal carries the leftover over, so the panel quota is
    # rarely a whole number of GB - computing "remaining" from volume_gb
    # showed up to a GB less than the panel. Null until the first sync after
    # this field was added; remaining_volume_gb falls back to volume_gb then.
    total_traffic_bytes = models.BigIntegerField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)

    # Per-renewal-cycle Telegram reminders. A successful renewal clears both
    # values, so the next allowance can warn once again without spamming the
    # customer every time the monitor runs.
    expiry_reminder_sent_at = models.DateTimeField(null=True, blank=True)
    low_volume_reminder_sent_at = models.DateTimeField(null=True, blank=True)

    # 3x-ui panel linkage
    xui_inbound_ids = models.JSONField(default=list, blank=True)
    xui_client_uuid = models.CharField(max_length=64, null=True, blank=True)
    xui_client_subid = models.CharField(max_length=64, null=True, blank=True)
    xui_client_email = models.CharField(max_length=150, null=True, blank=True, unique=True)
    subscription_link = models.URLField(max_length=500, blank=True)
    # A missing panel client must never erase the purchase/proof evidence.
    # Keep its panel identifier for an admin to investigate, but clear the
    # unusable public link and mark exactly when the absence was confirmed.
    panel_client_missing_at = models.DateTimeField(null=True, blank=True)

    # Soft delete. The customer can clear finished services out of their
    # list, but the row (and its payment proofs) stays for the admin -
    # hard-deleting would cascade away the only record that they ever paid.
    hidden_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.user.email} - {self.volume_gb}GB/{self.duration_days}d ({self.status})"

    @property
    def remaining_days(self):
        if not self.expires_at:
            return self.duration_days
        # Nearest whole day, not floor: a service activated for 30 days a
        # minute ago showed 29. Not ceil either: a renewal rounds the added
        # time UP to whole days (reset_subscription_period), so ceil showed 31.
        # Anything still running shows at least 1, never "0 days left".
        seconds = (self.expires_at - timezone.now()).total_seconds()
        if seconds <= 0:
            return 0
        return max(math.floor(seconds / 86400 + 0.5), 1)

    @property
    def is_unlimited_volume(self):
        # Convention shared with the 3x-ui panel: volume_gb == 0 means "no cap".
        return self.volume_gb == 0

    @property
    def is_unlimited_users(self):
        # Convention shared with the 3x-ui panel: max_concurrent_users == 0 means "no cap".
        return self.max_concurrent_users == 0

    @property
    def remaining_volume_gb(self):
        if self.is_unlimited_volume:
            return None
        total_bytes = self.total_traffic_bytes
        if total_bytes is None:
            total_bytes = self.volume_gb * (1024 ** 3)
        remaining = total_bytes - self.used_traffic_bytes
        return max(round(remaining / (1024 ** 3), 2), 0)

    @property
    def is_hidden(self):
        return self.hidden_at is not None

    @property
    def can_be_hidden(self):
        """
        Only finished services may be cleared away.

        An ACTIVE one is something they are still paying for, and a
        PENDING_APPROVAL one has money in flight - letting either disappear
        from the customer's own list would just generate support tickets.
        """
        return self.status in (
            SubscriptionStatusChoices.EXPIRED,
            SubscriptionStatusChoices.REJECTED,
            SubscriptionStatusChoices.CANCELLED,
        )

    @property
    def latest_payment_proof(self):
        # PaymentProof.Meta.ordering is ["-created_at"], so first() is newest.
        return self.payment_proofs.first()

    @property
    def is_expired(self):
        if self.status == SubscriptionStatusChoices.EXPIRED:
            return True
        if self.expires_at and timezone.now() > self.expires_at:
            return True
        return False


class GiftRedemption(models.Model):
    """Retain eligibility history after the temporary service is deleted."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="gift_redemptions")
    # Keep the campaign identity even after an admin deletes its plan.
    plan_key = models.UUIDField(db_index=True)
    plan_name = models.CharField(max_length=100)
    subscription = models.OneToOneField(
        UserVpnSubscription, on_delete=models.SET_NULL, null=True, blank=True, related_name="gift_redemption",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    activated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["plan_key", "user"], name="vpn_gift_plan_user_idx")]


def payment_proof_upload_to(instance, filename):
    """
    مسیر ذخیره فیش پرداخت کاربر:
    users/<user_id>/proofs/<subscription_id>/<short_uuid>.<ext>
    """
    # The extension is the only part of the original name we keep, and it
    # has to survive: PaymentReceiptView derives Content-Type from it via
    # mimetypes, so an extension-less key would be served as
    # application/octet-stream and download instead of rendering.
    ext = os.path.splitext(filename)[1].lower()
    if ext not in (".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".gif"):
        ext = ".jpg"

    short_uuid = uuid.uuid4().hex[:10]
    user_id = instance.subscription.user_id
    sub_id = instance.subscription_id

    return f"users/{user_id}/proofs/{sub_id}/{short_uuid}{ext}"


class PaymentProofKindChoices(models.TextChoices):
    PURCHASE = "purchase", "Initial Purchase"
    RENEWAL = "renewal", "Renewal / Top-up"


class PaymentProofSourceChoices(models.TextChoices):
    APP = "app", "App"
    BOT = "bot", "Telegram bot"


class PaymentProof(models.Model):
    """
    Manual card-to-card payment proof submitted by the user.

    A subscription can accumulate several of these over its lifetime: one
    for the initial purchase, then one per renewal - hence ForeignKey
    rather than OneToOne.

    Approval is always a human (admin) decision - the AI fields below are
    only an assistive opinion, never an auto-approval mechanism.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    subscription = models.ForeignKey(
        UserVpnSubscription, on_delete=models.CASCADE, related_name="payment_proofs",
    )
    kind = models.CharField(
        max_length=10,
        choices=PaymentProofKindChoices.choices,
        default=PaymentProofKindChoices.PURCHASE,
    )
    # Where the receipt was submitted, recorded by the caller. Not derived
    # from the buyer having a TelegramProfile: once an app account can be
    # connected to Telegram, its app receipts would read as bot ones.
    # (Unrelated to UserVpnSubscription.source, which is fixed vs custom.)
    source = models.CharField(
        max_length=10,
        choices=PaymentProofSourceChoices.choices,
        default=PaymentProofSourceChoices.APP,
    )
    amount = models.DecimalField(
        max_digits=12, decimal_places=2,
        blank=True,
        null=True,
        help_text="Amount this specific payment covers (snapshot at submission time)",
    )

    # Only meaningful for kind=RENEWAL - what the approval should add on
    # top of whatever the client currently has on the panel.
    extra_days = models.PositiveIntegerField(default=0)
    extra_gb = models.PositiveIntegerField(default=0)
    # When the approved change actually reached the panel. A renewal
    # approved while the current period still has BOTH volume and days left
    # is queued instead: approved, applied_at null, and the bot container's
    # monitor applies it the moment that period runs out.
    applied_at = models.DateTimeField(null=True, blank=True)

    # Private bucket: these are bank documents, served only through
    # PaymentReceiptView after a permission check - never a direct URL.
    receipt_image = models.FileField(
        upload_to=payment_proof_upload_to,
        # Two UUIDs in the path plus a phone-generated filename easily
        # exceeds FileField's 100-char default and fails on insert.
        max_length=500,
        storage=PrivateMediaStorage(),
        blank=True,
    )
    receipt_text = models.TextField(blank=True, help_text="Transaction reference / free text note from the user")

    ai_checked = models.BooleanField(default=False)
    ai_verdict = models.CharField(max_length=20, blank=True, help_text="e.g. 'likely_genuine', 'suspicious'")
    ai_notes = models.TextField(blank=True)

    is_approved = models.BooleanField(null=True, help_text="null = pending, True = approved, False = rejected")
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="reviewed_payment_proofs",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    admin_note = models.TextField(blank=True)

    # Outbox for the Telegram announcement. The web container never talks
    # to Telegram; the bot container polls for pending proofs with this
    # unset and claims each one by setting it (apps/bot/services/proof_notifier.py).
    admin_notified_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the receipt was posted to the Telegram admins. Empty = not announced yet.",
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["created_at"],
                condition=Q(admin_notified_at__isnull=True),
                name="vpn_proof_unannounced_idx",
            ),
        ]

    def __str__(self):
        return f"{self.kind} proof for {self.subscription_id} (approved={self.is_approved})"
