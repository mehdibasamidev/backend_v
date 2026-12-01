from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.db.models import Count, Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.vpn.models import PaymentProof

TEHRAN = ZoneInfo("Asia/Tehran")
PERIODS = ("day", "week", "month", "year")


def paid_receipts():
    return PaymentProof.objects.filter(is_approved=True, amount__gt=0).annotate(
        paid_at=Coalesce("reviewed_at", "created_at"),
    )


def user_payments(user):
    rows = list(paid_receipts().filter(subscription__user=user).order_by("-paid_at", "-pk"))
    return {
        "total": str(sum((row.amount for row in rows), Decimal("0.00"))),
        "count": len(rows),
        "items": [
            {"id": str(row.id), "amount": str(row.amount), "kind": row.kind,
             "source": row.source, "paid_at": row.paid_at}
            for row in rows
        ],
    }


def _boundaries(today, period):
    if period in ("day", "week"):
        if period == "week":
            today -= timedelta(days=(today.weekday() + 2) % 7)
        step = 7 if period == "week" else 1
        return [today + timedelta(days=offset * step) for offset in range(-11, 2)]
    if period == "month":
        month = today.year * 12 + today.month - 1
        return [date(value // 12, value % 12 + 1, 1) for value in range(month - 11, month + 2)]
    return [date(year, 1, 1) for year in range(today.year - 4, today.year + 2)]


def revenue_report(period):
    boundaries = _boundaries(timezone.localdate(timezone=TEHRAN), period)
    instants = [datetime.combine(day, time.min, tzinfo=TEHRAN) for day in boundaries]
    ranges = list(zip(instants, instants[1:]))
    aggregates = {}
    for index, (start, end) in enumerate(ranges):
        window = Q(paid_at__gte=start, paid_at__lt=end)
        aggregates[f"amount_{index}"] = Sum("amount", filter=window, default=Decimal("0.00"))
        aggregates[f"count_{index}"] = Count("pk", filter=window)
    totals = paid_receipts().filter(paid_at__gte=instants[0], paid_at__lt=instants[-1]).aggregate(**aggregates)
    return [
        {"start": start.date(), "end": end.date() - timedelta(days=1),
         "amount": str(totals[f"amount_{i}"]), "count": totals[f"count_{i}"]}
        for i, (start, end) in reversed(list(enumerate(ranges)))
    ]
