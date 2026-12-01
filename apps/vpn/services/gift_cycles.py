"""
Gift periods are windows of the Iranian (Jalali) calendar: one month such as
"1405-09" (Azar 1405), or the rolling last 3, 6 or 12 months.

Ranking, the minimum payment count and the "already gifted this period" check
all use the same window, keyed as "1405-09" or "1405-04..1405-09", so a
customer who used to buy a lot but stopped naturally drops out of the next
period while a second campaign is never blocked by the first.
"""

import re
from datetime import date, datetime, time, timezone as dt_timezone
from zoneinfo import ZoneInfo

from config.utils.exceptions import BadRequestException

TEHRAN = ZoneInfo("Asia/Tehran")
MONTHS = (
    "فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
    "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند",
)
CYCLE_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")
# Two years of choices cover "any month of this year" without a year picker.
CYCLE_CHOICES = 24
# Rolling ranges, in months, that the panel can pick instead of one month.
RANGE_MONTHS = (3, 6, 12)
DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
UTC = dt_timezone.utc


def fa_digits(value):
    return str(value).translate(DIGITS)


def to_gregorian(jy, jm, jd):
    """Jalali date -> (year, month, day) in the Gregorian calendar."""
    jy += 1595
    days = -355668 + (365 * jy) + (jy // 33) * 8 + ((jy % 33) + 3) // 4 + jd
    if jm < 7:
        days += (jm - 1) * 31
    else:
        days += (jm - 7) * 30 + 186
    gy = 400 * (days // 146097)
    days %= 146097
    if days > 36524:
        days -= 1
        gy += 100 * (days // 36524)
        days %= 36524
        if days >= 365:
            days += 1
    gy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        gy += (days - 1) // 365
        days = (days - 1) % 365
    gd = days + 1
    leap = (gy % 4 == 0 and gy % 100 != 0) or gy % 400 == 0
    month_days = [0, 31, 29 if leap else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
    gm = 1
    while gm <= 12 and gd > month_days[gm]:
        gd -= month_days[gm]
        gm += 1
    return gy, gm, gd


def from_gregorian(gy, gm, gd):
    """Gregorian date -> (year, month, day) in the Jalali calendar."""
    month_days = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
    gy2, gm2, gd2 = gy - 1600, gm - 1, gd - 1
    day_no = (
        365 * gy2 + (gy2 + 3) // 4 - (gy2 + 99) // 100 + (gy2 + 399) // 400
        + month_days[gm2] + gd2
    )
    if gm > 2 and ((gy % 4 == 0 and gy % 100 != 0) or gy % 400 == 0):
        day_no += 1
    j_day_no = day_no - 79
    j_np = j_day_no // 12053
    j_day_no %= 12053
    jy = 979 + 33 * j_np + 4 * (j_day_no // 1461)
    j_day_no %= 1461
    if j_day_no >= 366:
        jy += (j_day_no - 1) // 365
        j_day_no = (j_day_no - 1) % 365
    if j_day_no < 186:
        jm = 1 + j_day_no // 31
        jd = 1 + j_day_no % 31
    else:
        jm = 7 + (j_day_no - 186) // 30
        jd = 1 + (j_day_no - 186) % 30
    return jy, jm, jd


def today_jalali(today=None):
    day = today or datetime.now(TEHRAN).date()
    return from_gregorian(day.year, day.month, day.day)


def current_cycle(today=None):
    jy, jm, _ = today_jalali(today)
    return f"{jy:04d}-{jm:02d}"


def _cycle_of(month_index):
    """Month number since year zero -> "1405-09"."""
    return f"{month_index // 12:04d}-{month_index % 12 + 1:02d}"


def cycle_label(cycle):
    jy, jm = (int(part) for part in cycle.split("-"))
    return f"{MONTHS[jm - 1]} {fa_digits(jy)}"


def _month_start(cycle):
    jy, jm = (int(part) for part in cycle.split("-"))
    start_day = date(*to_gregorian(jy, jm, 1))
    if jm == 12:
        end_day = date(*to_gregorian(jy + 1, 1, 1))
    else:
        end_day = date(*to_gregorian(jy, jm + 1, 1))
    start = datetime.combine(start_day, time.min, tzinfo=TEHRAN)
    return start.astimezone(UTC), datetime.combine(
        end_day, time.min, tzinfo=TEHRAN,
    ).astimezone(UTC)


def parse_cycle(value=None, today=None):
    """Validate/normalise a cycle, defaulting to the current Jalali month."""
    value = (value or "").strip()
    if value:
        match = CYCLE_RE.match(value)
        if not match or not 1300 <= int(match.group(1)) <= 1500:
            raise BadRequestException("Choose a gift period like 1405-09.")
        cycle = f"{int(match.group(1)):04d}-{match.group(2)}"
    else:
        cycle = current_cycle(today)
    start, end = _month_start(cycle)
    return {
        "cycle": cycle,
        "label": cycle_label(cycle),
        "start": start,
        "end": end,
    }


def parse_period(cycle=None, months=None, today=None):
    """One Jalali month, or a rolling range of the last 3/6/12 months."""
    if not months:
        window = parse_cycle(cycle, today)
        window["months"] = None
        return window
    try:
        months = int(months)
    except (TypeError, ValueError):
        raise BadRequestException("Choose a period of 3, 6 or 12 months.")
    if months not in RANGE_MONTHS:
        raise BadRequestException("Choose a period of 3, 6 or 12 months.")
    jy, jm, _ = today_jalali(today)
    last = jy * 12 + jm - 1
    first = last - months + 1
    first_cycle, last_cycle = _cycle_of(first), _cycle_of(last)
    first_year, last_year = first // 12, last // 12
    first_label = MONTHS[first % 12]
    if first_year != last_year:
        first_label += f" {fa_digits(first_year)}"
    return {
        "cycle": f"{first_cycle}..{last_cycle}",
        "label": (
            f"{fa_digits(months)} ماه اخیر "
            f"({first_label} تا {MONTHS[last % 12]} {fa_digits(last_year)})"
        ),
        "start": _month_start(first_cycle)[0],
        "end": _month_start(_cycle_of(last + 1))[0],
        "months": months,
    }


def period_options(today=None):
    """Ranges first (the default choice), then the recent single months."""
    ranges = [
        {"value": f"months:{months}", "label": None, "months": months}
        for months in RANGE_MONTHS
    ]
    months = [
        {"value": option["value"], "label": option["label"], "months": None}
        for option in cycle_options(today=today)
    ]
    return ranges + months


def cycle_options(count=CYCLE_CHOICES, today=None):
    """Recent months, newest first, for the panel's period picker."""
    jy, jm, _ = today_jalali(today)
    options = []
    for _ in range(count):
        cycle = f"{jy:04d}-{jm:02d}"
        options.append({"value": cycle, "label": cycle_label(cycle)})
        jm -= 1
        if jm == 0:
            jy, jm = jy - 1, 12
    return options
