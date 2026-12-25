"""Telegram Bot API notifier and Persian blackout message formatter."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
import html
import time
from typing import Any

import requests

from jalali import (
    format_jalali,
    format_jalali_with_weekday,
    persian_weekday,
    to_persian_digits,
)

TELEGRAM_MAX_LEN = 4000


class TelegramSendError(RuntimeError):
    """Raised when sending a message to Telegram fails."""


@dataclass
class BillOutageReport:
    """Outage results for a single electricity bill."""

    bill_id: str
    title: str
    planned: list[dict[str, Any]]
    current: list[dict[str, Any]]
    planned_error: str | None = None
    current_error: str | None = None
    fallback_upcoming: list[dict[str, Any]] = field(default_factory=list)
    fallback_latest: dict[str, Any] | None = None
    last_checked_jalali: str | None = None


def _escape(value: Any, default: str = "نامشخص") -> str:
    text = str(value).strip() if value is not None else ""
    return html.escape(text or default)


def _format_outage_item(idx: int, item: dict[str, Any]) -> str:
    raw_date = item.get("outage_date")
    outage_date = html.escape(format_jalali_with_weekday(str(raw_date))) if raw_date else "نامشخص"
    outage_time = item.get("outage_time") or item.get("outage_start_time")
    stop_time = item.get("outage_stop_time")
    if outage_time and stop_time:
        time_range = f"{_escape(outage_time)} تا {_escape(stop_time)}"
    elif outage_time:
        time_range = _escape(outage_time)
    else:
        time_range = "نامشخص"

    reason = _escape(item.get("reason_outage"))
    address = _escape(item.get("address"))
    outage_no = item.get("outage_number")

    lines = [
        f"  {to_persian_digits(str(idx))}. 📅 <b>تاریخ:</b> {outage_date}",
        f"     ⏰ <b>ساعت:</b> {to_persian_digits(time_range)}",
        f"     📝 <b>علت:</b> {reason}",
        f"     📍 <b>آدرس:</b> {address}",
    ]
    if outage_no:
        lines.append(f"     🔢 <b>شماره پرونده:</b> <code>{_escape(outage_no)}</code>")
    return "\n".join(lines)


def _clean_error_for_user(error: str) -> str:
    text = str(error or "").strip()
    lower = text.lower()
    if "timed out" in lower or "timeout" in lower:
        return "پاسخ‌گویی سرور شرکت توزیع برق با تاخیر/تایم‌اوت مواجه شد."
    if lower.startswith("network error"):
        return "خطا در برقراری ارتباط با سرور برق من."
    return text


def _format_fallback_lines(report: BillOutageReport) -> list[str]:
    lines: list[str] = []
    if report.fallback_upcoming:
        lines.append(
            f"📌 <b>آخرین اطلاعات ثبت‌شده برای روزهای پیش‌رو ({to_persian_digits(str(len(report.fallback_upcoming)))} مورد):</b>"
        )
        for idx, item in enumerate(report.fallback_upcoming, start=1):
            lines.append(_format_outage_item(idx, item))
    elif report.fallback_latest:
        latest = report.fallback_latest
        raw_latest_date = latest.get("outage_date")
        outage_date = (
            html.escape(format_jalali_with_weekday(str(raw_latest_date)))
            if raw_latest_date
            else "نامشخص"
        )
        start = latest.get("outage_time") or ""
        stop = latest.get("outage_stop_time") or ""
        time_str = f"{start} تا {stop}" if start and stop else (start or "نامشخص")
        reason = _escape(latest.get("reason_outage"))
        if report.last_checked_jalali:
            checked = to_persian_digits(_escape(report.last_checked_jalali))
            lines.append(
                f"📩 <b>آخرین وضعیت:</b> تا آخرین بررسی موفق ({checked}) خاموشی آینده‌ای نبود؛ "
                f"آخرین پیام قبلی در «پیام‌های من»: {outage_date} ساعت {to_persian_digits(_escape(time_str))} - {reason}."
            )
        else:
            lines.append(
                f"📩 <b>آخرین وضعیت در «پیام‌های من»:</b> پیام جدیدی برای روزهای آینده نیست "
                f"(آخرین مورد قبلی: {outage_date} ساعت {to_persian_digits(_escape(time_str))} - {reason})."
            )
    elif report.last_checked_jalali:
        checked = to_persian_digits(_escape(report.last_checked_jalali))
        lines.append(f"📩 <i>در آخرین بررسی موفق ({checked}) خاموشی ثبت نشده بود.</i>")
    else:
        lines.append("📩 <i>در بخش «پیام‌های من» نیز پیامی برای این شناسه یافت نشد.</i>")
    return lines


def format_blackout_report(
    reports: list[BillOutageReport],
    today: date,
    from_date: str,
    to_date: str,
) -> str:
    """Format daily planned and current blackout reports into Telegram HTML."""
    weekday = persian_weekday(today)
    today_fa = to_persian_digits(format_jalali(today))
    from_fa = to_persian_digits(from_date)
    to_fa = to_persian_digits(to_date)

    sections = [
        "⚡ <b>گزارش روزانه خاموشی برق من</b>",
        f"📅 <b>{weekday} {today_fa}</b> (بازه {from_fa} تا {to_fa})",
    ]

    for report in reports:
        bill_header = f"\n🔹 <b>{_escape(report.title, report.bill_id)}</b> (شناسه: <code>{_escape(report.bill_id)}</code>)"
        sections.append(bill_header)

        if report.planned_error:
            sections.append(
                f"⚠️ <b>خطا در دریافت خاموشی برنامه‌ریزی‌شده:</b> {_escape(_clean_error_for_user(report.planned_error))}"
            )
            if report.fallback_upcoming or report.fallback_latest or report.last_checked_jalali:
                sections.extend(_format_fallback_lines(report))
        elif report.planned:
            sections.append(
                f"🗓 <b>خاموشی‌های برنامه‌ریزی‌شده ({to_persian_digits(str(len(report.planned)))} مورد):</b>"
            )
            for idx, item in enumerate(report.planned, start=1):
                sections.append(_format_outage_item(idx, item))
        else:
            sections.append("✅ در این بازه خاموشی برنامه‌ریزی‌شده‌ای ثبت نشده است.")

        if report.current:
            sections.append(
                f"⚠️ <b>خاموشی‌های جاری ({to_persian_digits(str(len(report.current)))} مورد):</b>"
            )
            for idx, item in enumerate(report.current, start=1):
                sections.append(_format_outage_item(idx, item))
        elif report.current_error:
            sections.append(
                f"ℹ️ <i>استعلام خاموشی جاری ناموفق بود: {_escape(_clean_error_for_user(report.current_error))}</i>"
            )

    return "\n".join(sections)


def format_auth_expired_message() -> str:
    """Return a Persian notification instructing the user to refresh login."""
    return (
        "⚠️ <b>نشست سایت برق من منقضی شده است</b>\n\n"
        "ربات نتوانست اطلاعات خاموشی امروز را دریافت کند چون نیاز به ورود مجدد وجود دارد.\n"
        "لطفاً روی سیستم خود فایل <code>login.bat</code> را اجرا کرده و یک‌بار با کد تایید وارد شوید."
    )


def format_bargheman_disruption_message(
    reports: list[BillOutageReport] | None = None,
    today: date | None = None,
) -> str:
    """Return a Persian notice when Bargheman servers fail, including My Messages fallback."""
    lines = ["⚠️ <b>اختلال موقت در سرور برق من</b>"]
    if today is not None:
        lines.append(f"📅 <b>{persian_weekday(today)} {to_persian_digits(format_jalali(today))}</b>")
    lines.extend(
        [
            "",
            "در حال حاضر سرورهای سامانه «برق من» دچار اختلال هستند و امکان دریافت جدول خاموشی وجود ندارد.",
            "به‌محض برقراری ارتباط و بررسی، آخرین خبر قطعی برق در کانال قرار خواهد گرفت.",
        ]
    )

    if reports:
        has_any_fallback = any(
            r.fallback_upcoming or r.fallback_latest or r.last_checked_jalali for r in reports
        )
        if has_any_fallback:
            lines.append("")
            lines.append("🗂 <b>آخرین اطلاعات ذخیره‌شده و بخش «پیام‌های من»:</b>")
            for report in reports:
                lines.append(
                    f"\n🔹 <b>{_escape(report.title, report.bill_id)}</b> (شناسه: <code>{_escape(report.bill_id)}</code>)"
                )
                lines.extend(_format_fallback_lines(report))

    return "\n".join(lines)


def split_telegram_message(text: str, max_len: int = TELEGRAM_MAX_LEN) -> list[str]:
    """Split a long Telegram message cleanly along line breaks."""
    if len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    current_lines: list[str] = []
    current_len = 0

    for line in text.splitlines():
        add_len = len(line) + (1 if current_lines else 0)
        if current_lines and current_len + add_len > max_len:
            chunks.append("\n".join(current_lines))
            current_lines = [line]
            current_len = len(line)
        elif len(line) > max_len:
            if current_lines:
                chunks.append("\n".join(current_lines))
                current_lines = []
                current_len = 0
            for start in range(0, len(line), max_len):
                chunks.append(line[start : start + max_len])
        else:
            current_lines.append(line)
            current_len += add_len

    if current_lines:
        chunks.append("\n".join(current_lines))
    return chunks


class TelegramNotifier:
    """Sends messages to a Telegram channel using optional proxy settings."""

    def __init__(
        self,
        bot_token: str,
        channel_id: str,
        proxy_url: str | None = None,
        timeout: int = 20,
    ) -> None:
        self.bot_token = bot_token.strip()
        self.channel_id = str(channel_id).strip()
        self.timeout = timeout
        self.http = requests.Session()

        if proxy_url == "system":
            self.http.trust_env = True
        elif proxy_url:
            self.http.trust_env = False
            self.http.proxies = {"http": proxy_url, "https": proxy_url}
        else:
            self.http.trust_env = False
            self.http.proxies = {}

    def send_message(
        self,
        text: str,
        chat_id: str | None = None,
        parse_mode: str = "HTML",
        retries: int = 3,
        retry_delay: float = 5.0,
    ) -> None:
        """Send text (split into chunks if needed) to the target Telegram channel/chat."""
        target = str(chat_id or self.channel_id).strip()
        if not self.bot_token or self.bot_token == "YOUR_BOT_TOKEN_HERE":
            raise TelegramSendError("Telegram bot token is not configured in config.json.")
        if not target or target.startswith("@your_channel"):
            raise TelegramSendError("Telegram channel_id is not configured in config.json.")

        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        for chunk in split_telegram_message(text):
            last_exc: Exception | None = None
            resp = None
            for attempt in range(retries + 1):
                try:
                    resp = self.http.post(
                        url,
                        json={
                            "chat_id": target,
                            "text": chunk,
                            "parse_mode": parse_mode,
                            "disable_web_page_preview": True,
                        },
                        timeout=self.timeout,
                    )
                    break
                except requests.RequestException as exc:
                    last_exc = exc
                    if attempt < retries:
                        time.sleep(retry_delay)
                        continue
                    raise TelegramSendError(
                        f"Network error sending Telegram message: {exc}"
                    ) from exc

            assert resp is not None
            try:
                body = resp.json()
            except ValueError:
                body = {}

            if resp.status_code >= 400 or not body.get("ok"):
                desc = body.get("description") or resp.text[:300]
                raise TelegramSendError(
                    f"Telegram API error (HTTP {resp.status_code}): {desc}"
                )
