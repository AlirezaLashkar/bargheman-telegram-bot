"""CLI entry point for Bargheman daily blackout fetcher and Telegram notifier."""

from __future__ import annotations

import argparse
from datetime import timedelta
import json
import logging
from pathlib import Path
import sys
from typing import Any

from bargheman_client import (
    AuthExpiredError,
    BarghemanApiError,
    BarghemanClient,
    BarghemanSessionData,
    login_via_browser,
)
from jalali import format_jalali, tehran_today, to_english_digits
from telegram_notifier import (
    BillOutageReport,
    TelegramNotifier,
    TelegramSendError,
    format_auth_expired_message,
    format_blackout_report,
)

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = BASE_DIR / "config.json"
DEFAULT_SESSION_PATH = BASE_DIR / "session.json"
DEFAULT_LOG_PATH = BASE_DIR / "logs" / "bot.log"


def configure_logging(log_path: Path) -> logging.Logger:
    """Configure console + rotating file-friendly logging in UTF-8."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("bargheman_bot")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)
    return logger


def load_config(config_path: Path) -> dict[str, Any]:
    if not config_path.exists():
        raise FileNotFoundError(
            f"Config file not found at {config_path}. Copy config.example.json to config.json and fill it in."
        )
    return json.loads(config_path.read_text(encoding="utf-8"))


def resolve_bills(client: BarghemanClient, configured_bills: list[Any]) -> list[dict[str, str]]:
    """Use configured bill_ids if provided, otherwise fetch all bills from the account."""
    if configured_bills:
        account_titles = {}
        try:
            for b in client.get_user_bills():
                account_titles[b["bill_id"]] = b["title"]
        except BarghemanApiError:
            pass

        resolved: list[dict[str, str]] = []
        for entry in configured_bills:
            if isinstance(entry, dict):
                bill_id = to_english_digits(str(entry.get("bill_id", "")).strip())
                title = str(entry.get("title") or account_titles.get(bill_id) or bill_id)
            else:
                bill_id = to_english_digits(str(entry).strip())
                title = account_titles.get(bill_id, bill_id)
            if bill_id:
                resolved.append({"bill_id": bill_id, "title": title})
        return resolved

    return client.get_user_bills()


def cmd_login(args: argparse.Namespace, logger: logging.Logger) -> int:
    config = load_config(Path(args.config)) if Path(args.config).exists() else {}
    channel = config.get("bargheman_browser_channel", "msedge")
    logger.info("Opening browser (no proxy) for Bargheman login...")
    session = login_via_browser(
        session_path=Path(args.session),
        browser_channel=channel,
        timeout_seconds=args.timeout,
    )
    logger.info(
        "Login succeeded and saved to %s (mobile=%s, expires_at=%s).",
        args.session,
        session.mobile or "unknown",
        session.expires_at or "unknown",
    )
    return 0


def cmd_test_telegram(args: argparse.Namespace, logger: logging.Logger) -> int:
    config = load_config(Path(args.config))
    notifier = TelegramNotifier(
        bot_token=config.get("telegram_bot_token", ""),
        channel_id=config.get("telegram_channel_id", ""),
        proxy_url=config.get("telegram_proxy"),
    )
    notifier.send_message("✅ اتصال ربات برق من به کانال تلگرام با موفقیت برقرار شد.")
    logger.info("Test Telegram message sent successfully.")
    return 0


def cmd_run(args: argparse.Namespace, logger: logging.Logger) -> int:
    config = load_config(Path(args.config))
    notifier = TelegramNotifier(
        bot_token=config.get("telegram_bot_token", ""),
        channel_id=config.get("telegram_channel_id", ""),
        proxy_url=config.get("telegram_proxy"),
    )

    try:
        session_data = BarghemanSessionData.from_file(Path(args.session))
        client = BarghemanClient(session_data=session_data)

        bills = resolve_bills(client, config.get("bill_ids") or [])
        if not bills:
            logger.warning("No bills found in config.json or Bargheman account.")
            if config.get("send_when_empty", True):
                notifier.send_message(
                    "⚠️ هیچ شناسه قبضی در حساب برق من یا فایل config.json پیدا نشد."
                )
            return 1

        today = tehran_today()
        days_ahead = int(config.get("days_ahead", 5))
        from_date = format_jalali(today)
        to_date = format_jalali(today + timedelta(days=days_ahead))
        include_current = bool(config.get("include_current_blackouts", True))

        reports: list[BillOutageReport] = []
        total_outages = 0
        has_errors = False
        for bill in bills:
            planned: list[dict[str, Any]] = []
            current: list[dict[str, Any]] = []
            planned_error: str | None = None
            current_error: str | None = None

            try:
                planned = client.get_planned_blackouts(bill["bill_id"], from_date, to_date)
            except BarghemanApiError as exc:
                planned_error = str(exc)
                has_errors = True
                logger.warning(
                    "PlannedBlackoutsReport failed for bill %s (%s): %s",
                    bill["bill_id"],
                    bill["title"],
                    exc,
                )

            if include_current:
                try:
                    current = client.get_current_blackouts(bill["bill_id"], from_date)
                except BarghemanApiError as exc:
                    current_error = str(exc)
                    logger.warning(
                        "BlackoutsReport failed for bill %s (%s): %s",
                        bill["bill_id"],
                        bill["title"],
                        exc,
                    )

            total_outages += len(planned) + len(current)
            reports.append(
                BillOutageReport(
                    bill_id=bill["bill_id"],
                    title=bill["title"],
                    planned=planned,
                    current=current,
                    planned_error=planned_error,
                    current_error=current_error,
                )
            )

        logger.info(
            "Fetched blackouts for %d bill(s) (%s..%s): %d outage(s).",
            len(reports),
            from_date,
            to_date,
            total_outages,
        )

        if total_outages == 0 and not has_errors and not config.get("send_when_empty", True):
            logger.info("No outages found and send_when_empty=false; skipping Telegram post.")
            return 0

        message = format_blackout_report(
            reports=reports,
            today=today,
            from_date=from_date,
            to_date=to_date,
        )
        if args.dry_run:
            print(message)
            logger.info("Dry run complete (message printed, not sent to Telegram).")
            return 0

        notifier.send_message(message)
        logger.info("Daily blackout report sent to Telegram channel.")
        return 0

    except AuthExpiredError as exc:
        logger.error("Authentication expired: %s", exc)
        if not args.dry_run:
            try:
                notifier.send_message(format_auth_expired_message())
                logger.info("Sent auth-expired alert to Telegram.")
            except TelegramSendError as tg_exc:
                logger.error("Also failed to send auth-expired alert: %s", tg_exc)
        return 2
    except (BarghemanApiError, TelegramSendError, FileNotFoundError) as exc:
        logger.error("Run failed: %s", exc)
        return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Bargheman daily outage Telegram bot")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="Path to config.json")
    parser.add_argument("--session", default=str(DEFAULT_SESSION_PATH), help="Path to session.json")

    sub = parser.add_subparsers(dest="command", required=True)

    p_login = sub.add_parser("login", help="Open browser without proxy to log in once")
    p_login.add_argument("--timeout", type=int, default=300, help="Login wait timeout in seconds")

    p_run = sub.add_parser("run", help="Fetch outages and post to Telegram")
    p_run.add_argument("--dry-run", action="store_true", help="Print message instead of sending")

    sub.add_parser("test-telegram", help="Send a test message to Telegram")
    return parser


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    logger = configure_logging(DEFAULT_LOG_PATH)
    parser = build_parser()
    args = parser.parse_args()

    if args.command == "login":
        return cmd_login(args, logger)
    if args.command == "test-telegram":
        return cmd_test_telegram(args, logger)
    if args.command == "run":
        return cmd_run(args, logger)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
