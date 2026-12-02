from decimal import Decimal


def fa_price(value) -> str:
    formatted = f"{value:,.0f}"
    return formatted.translate(
        str.maketrans(
            "0123456789,",
            "۰۱۲۳۴۵۶۷۸۹٬",
        )
    ) + " تومان"


# Bidi marks. Telegram lays out every line with the Unicode bidi algorithm,
# and these lines mix Persian with Latin (the panel client name):
#   - a Persian digit right after a Latin word is read as part of it, so
#     "A12 — ۱۰ گیگ" came out as "۱۰ — A12 گیگ";
#   - "ℹ️" is itself a strong LEFT-to-right character, so a line starting
#     with it was laid out left to right.
# RLM at the start makes a line right to left; LRM...LRM keeps a Latin name
# whole, and the RLM after it ends its run so what follows isn't pulled in.
RLM = "\u200f"
LRM = "\u200e"

_FA_DIGITS = str.maketrans("0123456789.", "۰۱۲۳۴۵۶۷۸۹٫")


def rtl_line(text):
    """Force a right-to-left line, whatever character it starts with."""
    return f"{RLM}{text}"


def fa_number(value):
    """20.0 -> "۲۰", 1.25 -> "۱٫۲۵": Persian digits, no pointless ".0"."""
    text = f"{value:.2f}".rstrip("0").rstrip(".") if isinstance(value, float) else str(value)
    return text.translate(_FA_DIGITS)


def duration_label(days):
    return "بدون محدودیت زمانی" if days == 0 else f"{fa_number(days)} روز"


def fa_decimal_amount(value):
    digits = f"{Decimal(value):,.2f}".rstrip("0").rstrip(".")
    return fa_number(digits).replace(",", "٬")


def client_name(email):
    """The panel client name ("user-6vfa"), safe inside Persian text."""
    return f"{LRM}{email}{LRM}{RLM}" if email else ""


def service_name(subscription):
    return subscription.label or (
        subscription.plan.name if subscription.plan else "پلن سفارشی"
    )


def service_label(subscription):
    """
    "user-6vfa | ۲۰ گیگ ۳۰ روزه" - how one service is named in every bot
    message and button. The panel client name tells two services of the same
    plan apart, and it is what the customer's VPN app shows too.
    """
    if not subscription.xui_client_email:
        return service_name(subscription)
    return f"{client_name(subscription.xui_client_email)} | {service_name(subscription)}"


def activation_message(subscription):
    """
    The one message the buyer gets - purchase and renewal alike - when the
    service goes live at submission. The receipt is approved later, so the
    customer is told once here; the approval must not send a second one.
    """
    lines = [
        "🎉 سرویست فعال شد!",
        "پرداخت به صورت هوشمند تایید شده و بعد از بررسی ادمین نهایی می‌شود.",
        "",
        rtl_line(f"سرویس: {service_label(subscription)}"),
        f"مدت: {duration_label(subscription.duration_days)}",
    ]
    if subscription.subscription_link:
        lines += [
            "",
            "🔗 لینک اشتراک شما",
            subscription.subscription_link,
            "",
            "راهنما: لینک را کپی کن و در برنامهٔ اتصال، گزینهٔ افزودن اشتراک از لینک را بزن.",
        ]
    return "\n".join(lines)
