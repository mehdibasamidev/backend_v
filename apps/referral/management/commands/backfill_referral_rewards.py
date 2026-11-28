from datetime import datetime, time

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import F, OuterRef, Subquery
from zoneinfo import ZoneInfo

from apps.referral.models import Referral, ReferralSettings, RewardKind
from apps.referral.services.rewards import award_first_purchase, lock_reward_users, paid_purchases
from apps.vpn.models import PaymentProof


class Command(BaseCommand):
    help = "Preview missed first-purchase rewards. Use --apply to add credits or coupons and queue Telegram notices."

    def add_arguments(self, parser):
        parser.add_argument("--since", required=True, help="First eligible approval date (YYYY-MM-DD, Tehran time)")
        parser.add_argument("--apply", action="store_true")

    def handle(self, *, since, apply, **options):
        try:
            day = datetime.strptime(since, "%Y-%m-%d").date()
        except ValueError as exc:
            raise CommandError("Use YYYY-MM-DD for --since") from exc
        cutoff = datetime.combine(day, time.min, tzinfo=ZoneInfo("Asia/Tehran"))
        policy = ReferralSettings.objects.first()
        if not policy or policy.reward_kind == RewardKind.DISABLED or policy.reward_value <= 0:
            raise CommandError("Enable a valid referral reward policy before calculating compensation.")

        first = paid_purchases(OuterRef("referred_user_id")).order_by("reviewed_at", "created_at", "pk")
        proof_ids = PaymentProof.objects.filter(reviewed_at__gte=cutoff).values("pk")
        candidates = list(
            Referral.objects.filter(referrer__is_active=True, is_rewarded=False, reward__isnull=True)
            .exclude(referrer_id=F("referred_user_id"))
            .annotate(first_proof=Subquery(first.values("pk")[:1]))
            .annotate(first_approval=Subquery(first.values("reviewed_at")[:1]))
            .filter(first_proof__in=proof_ids, first_approval__gte=F("created_at"))
        )
        self.stdout.write(
            f"Candidates: {len(candidates)}; policy: {policy.reward_kind} {policy.reward_value}; "
            f"since: {cutoff.isoformat()}"
        )
        if not apply:
            return

        awarded = 0
        for candidate in candidates:
            with transaction.atomic():
                users = lock_reward_users(candidate.referrer_id, candidate.referred_user_id)
                if not any(user.pk == candidate.referrer_id and user.is_active for user in users):
                    continue
                referral = Referral.objects.filter(
                    pk=candidate.pk, referrer_id=candidate.referrer_id,
                    referred_user_id=candidate.referred_user_id,
                    is_rewarded=False, reward__isnull=True,
                ).first()
                proof = PaymentProof.objects.filter(
                    pk=candidate.first_proof, reviewed_at__gte=cutoff,
                    subscription__user_id=candidate.referred_user_id,
                    is_approved=True,
                ).select_related("subscription").first()
                if proof and proof.reviewed_at >= candidate.created_at:
                    awarded += bool(award_first_purchase(proof, referral, policy=policy))
        self.stdout.write(self.style.SUCCESS(f"Awarded: {awarded}. Telegram notices will be sent by the bot."))
