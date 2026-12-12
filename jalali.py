"""Pure-Python Gregorian to Jalali (Solar Hijri) date conversion utilities."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))

_PERSIAN_WEEKDAYS = (
    "دوشنبه",
    "سه‌شنبه",
    "چهارشنبه",
    "پنج‌شنبه",
    "جمعه",
    "شنبه",
    "یک‌شنبه",
)

_PERSIAN_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
_ENGLISH_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def gregorian_to_jalali(gy: int, gm: int, gd: int) -> tuple[int, int, int]:
    """Convert a Gregorian date (year, month, day) to Jalali (year, month, day)."""
    g_d_m = (0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334)
    gy2 = gy + 1 if gm > 2 else gy
    days = (
        355666
        + (365 * gy)
        + ((gy2 + 3) // 4)
        - ((gy2 + 99) // 100)
        + ((gy2 + 399) // 400)
        + gd
        + g_d_m[gm - 1]
    )
    jy = -1595 + (33 * (days // 12053))
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        jm = 1 + (days // 31)
        jd = 1 + (days % 31)
    else:
        jm = 7 + ((days - 186) // 30)
        jd = 1 + ((days - 186) % 30)
    return jy, jm, jd


def format_jalali(d: date) -> str:
    """Format a date as Jalali YYYY/MM/DD using ASCII digits (expected by Bargheman API)."""
    jy, jm, jd = gregorian_to_jalali(d.year, d.month, d.day)
    return f"{jy:04d}/{jm:02d}/{jd:02d}"


def tehran_today() -> date:
    """Return today's date in Asia/Tehran (+03:30)."""
    return datetime.now(TEHRAN_TZ).date()


def persian_weekday(d: date) -> str:
    """Return the Persian weekday name for a given date."""
    return _PERSIAN_WEEKDAYS[d.weekday()]


def to_persian_digits(text: str) -> str:
    """Convert ASCII digits in text to Persian digits."""
    return str(text).translate(_PERSIAN_DIGITS)


def to_english_digits(text: str) -> str:
    """Convert Persian/Arabic-Indic digits in text to ASCII digits."""
    return str(text).translate(_ENGLISH_DIGITS)
