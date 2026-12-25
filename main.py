"""CLI entry point for Bargheman daily blackout fetcher and Telegram notifier."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta
import json
import logging
from pathlib import Path
import sys
from typing import Any, Iterator

try:
    import msvcrt
except ImportError:  # pragma: no cover
    msvcrt = None  # type: ignore[assignment]

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

from bargheman_client import (
    AuthExpiredError,
    BarghemanApiError,
    BarghemanClient,
    BarghemanSessionData,
    collect_fallback_notifications,
    filter_upcoming_outages,
    login_via_browser,
    merge_upcoming_outages,
)
from jalali import TEHRAN_TZ, format_jalali, tehran_today, to_english_digits
from telegram_notifier import (
    BillOutageReport,
    TelegramNotifier,
    TelegramSendError,
    format_auth_expired_message,
    format_bargheman_disruption_message,
    format_blackout_report,
)

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = BASE_DIR / "config.json"
DEFAULT_SESSION_PATH = BASE_DIR / "session.json"
DEFAULT_STATE_PATH = BASE_DIR / "state.json"
DEFAULT_LOG_PATH = BASE_DIR / "logs" / "bot.log"


def configure_logging(log_path: Path) -> logging.Logger:
    """Configure console + file logging in UTF-8 (safe under pythonw.exe)."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("bargheman_bot")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    if sys.stdout is not None:
        stream_handler = logging.StreamHandler(sys.stdout)
        stream_handler.setFormatter(formatter)
        logger.addHandler(stream_handler)
    return logger


def load_state(state_path: Path) -> dict[str, Any]:
    default: dict[str, Any] = {
        "sent_slots": [],
        "outage_notice_slots": [],
        "last_known_planned": {},
    }
    if not state_path.exists():
        return default
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return default
        data.setdefault("sent_slots", [])
        data.setdefault("outage_notice_slots", [])
        if not isinstance(data.get("last_known_planned"), dict):
            data["last_known_planned"] = {}
        return data
    except (OSError, json.JSONDecodeError):
        return default


def save_state(state_path: Path, state: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


@contextmanager
def _acquire_run_lock(lock_path: Path) -> Iterator[bool]:
    """Acquire an exclusive non-blocking process lock so two runs never overlap."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+b")
    locked = False
    try:
        fh.seek(0)
        if msvcrt is not None:
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                locked = True
            except OSError:
                locked = False
        elif fcntl is not None:  # pragma: no cover
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except OSError:
                locked = False
        else:  # pragma: no cover
            locked = True
        yield locked
    finally:
        if locked:
            try:
                fh.seek(0)
                if msvcrt is not None:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                elif fcntl is not None:  # pragma: no cover
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


def get_due_slot(
    run_times: list[str],
    state: dict[str, Any],
    now: datetime | None = None,
) -> str | None:
    """Return the latest scheduled HH:MM slot today that is due and not yet sent."""
    current = now or datetime.now(TEHRAN_TZ)
    if current.tzinfo is None:
        current = current.replace(tzinfo=TEHRAN_TZ)
    else:
        current = current.astimezone(TEHRAN_TZ)

    sent_slots = set(state.get("sent_slots") or [])
    today = current.date()
    latest_due: tuple[datetime, str] | None = None

    for raw_time in run_times:
        text = str(raw_time).strip()
        try:
            hour_s, min_s = text.split(":", 1)
            hour, minute = int(hour_s), int(min_s)
            slot_dt = datetime(today.year, today.month, today.day, hour, minute, tzinfo=TEHRAN_TZ)
        except ValueError:
            continue
        if slot_dt <= current:
            slot_key = f"{today.isoformat()}_{hour:02d}:{minute:02d}"
            if latest_due is None or slot_dt > latest_due[0]:
                latest_due = (slot_dt, slot_key)

    if latest_due is None:
        return None
    return None if latest_due[1] in sent_slots else latest_due[1]


def _record_slot(
    state_path: Path, state: dict[str, Any], field: str, slot_key: str | None
) -> None:
    if not slot_key:
        return
    slots = list(state.get(field) or [])
    if slot_key not in slots:
        slots.append(slot_key)
    state[field] = slots[-30:]
    save_state(state_path, state)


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
    state_path = Path(getattr(args, "state", DEFAULT_STATE_PATH))
    lock_path = state_path.with_suffix(".lock")

    with _acquire_run_lock(lock_path) as acquired:
        if not acquired:
            logger.info("Another run is already in progress; skipping duplicate execution.")
            return 0
        return _execute_run(args, logger, config, state_path)


def _execute_run(
    args: argparse.Namespace,
    logger: logging.Logger,
    config: dict[str, Any],
    state_path: Path,
) -> int:
    state = load_state(state_path)
    run_times = config.get("run_times") or ([config["run_time"]] if config.get("run_time") else [])
    due_slot = get_due_slot(run_times, state) if run_times else None

    if getattr(args, "if_due", False) and due_slot is None:
        return 0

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
        now_tehran = datetime.combine(
            today, datetime.now(TEHRAN_TZ).time(), tzinfo=TEHRAN_TZ
        )
        days_ahead = int(config.get("days_ahead", 5))
        from_date = format_jalali(today)
        to_date = format_jalali(today + timedelta(days=days_ahead))
        include_current = bool(config.get("include_current_blackouts", True))

        reports: list[BillOutageReport] = []
        total_outages = 0
        has_errors = False
        cache_updated = False
        last_known = state.setdefault("last_known_planned", {})

        for bill in bills:
            planned: list[dict[str, Any]] = []
            current: list[dict[str, Any]] = []
            planned_error: str | None = None
            current_error: str | None = None

            try:
                raw_planned = client.get_planned_blackouts(bill["bill_id"], from_date, to_date)
                planned = filter_upcoming_outages(raw_planned, now=now_tehran)
                last_known[bill["bill_id"]] = {
                    "fetched_jalali": from_date,
                    "items": planned,
                }
                cache_updated = True
            except BarghemanApiError as exc:
                planned_error = str(exc)
                has_errors = True
                logger.warning(
                    "PlannedBlackoutsReport failed for bill %s (%s): %s",
                    bill["bill_id"],
                    bill["title"],
                    exc,
                )

            if include_current and not (planned_error and "Network error" in planned_error):
                try:
                    raw_current = client.get_current_blackouts(bill["bill_id"], from_date)
                    current = filter_upcoming_outages(raw_current, now=now_tehran)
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

        if cache_updated and not args.dry_run:
            save_state(state_path, state)

        failed_reports = [r for r in reports if r.planned_error is not None]
        if failed_reports:
            notifications: list[dict[str, Any]] = []
            try:
                notifications = client.get_notifications(page=1, page_size=50, include_read=True)
            except BarghemanApiError as exc:
                logger.warning("Fallback /api/notifications check failed: %s", exc)

            fallback_map = collect_fallback_notifications(
                notifications=notifications,
                bill_ids=[r.bill_id for r in failed_reports],
                from_date=from_date,
                now=now_tehran,
            )
            for r in failed_reports:
                cached_entry = last_known.get(r.bill_id) if isinstance(last_known, dict) else None
                cached_items = (
                    cached_entry.get("items", [])
                    if isinstance(cached_entry, dict) and isinstance(cached_entry.get("items"), list)
                    else []
                )
                cached_date = (
                    cached_entry.get("fetched_jalali")
                    if isinstance(cached_entry, dict)
                    else None
                )
                fb = fallback_map.get(r.bill_id) or {"upcoming": [], "latest_past": None}
                r.fallback_upcoming = merge_upcoming_outages(
                    cached_items=cached_items,
                    notification_items=fb["upcoming"],
                    from_date=from_date,
                    now=now_tehran,
                )
                r.fallback_latest = fb["latest_past"]
                r.last_checked_jalali = cached_date

        all_planned_failed = bool(reports) and len(failed_reports) == len(reports)
        if all_planned_failed:
            disruption_msg = format_bargheman_disruption_message(reports=reports, today=today)
            if args.dry_run:
                print(disruption_msg)
                logger.info("Dry run: all bills failed; disruption notice printed.")
                return 1
            noticed_slots = set(state.get("outage_notice_slots") or [])
            if due_slot and due_slot in noticed_slots:
                logger.info(
                    "Bargheman still disrupted for slot %s; keeping slot pending for retry.",
                    due_slot,
                )
            else:
                notifier.send_message(disruption_msg)
                _record_slot(state_path, state, "outage_notice_slots", due_slot)
                logger.warning(
                    "All bills failed; sent disruption notice to Telegram and left slot %s pending for retry.",
                    due_slot or "manual",
                )
            return 1

        if total_outages == 0 and not has_errors and not config.get("send_when_empty", True):
            logger.info("No outages found and send_when_empty=false; skipping Telegram post.")
            if not args.dry_run:
                _record_slot(state_path, state, "sent_slots", due_slot)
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
        _record_slot(state_path, state, "sent_slots", due_slot)
        logger.info("Daily blackout report sent to Telegram channel.")
        return 0

    except AuthExpiredError as exc:
        logger.error("Authentication expired: %s", exc)
        if not args.dry_run:
            try:
                notifier.send_message(format_auth_expired_message())
                _record_slot(state_path, state, "sent_slots", due_slot)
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
    parser.add_argument("--state", default=str(DEFAULT_STATE_PATH), help="Path to state.json")

    sub = parser.add_subparsers(dest="command", required=True)

    p_login = sub.add_parser("login", help="Open browser without proxy to log in once")
    p_login.add_argument("--timeout", type=int, default=300, help="Login wait timeout in seconds")

    p_run = sub.add_parser("run", help="Fetch outages and post to Telegram")
    p_run.add_argument("--dry-run", action="store_true", help="Print message instead of sending")
    p_run.add_argument(
        "--if-due",
        action="store_true",
        help="Run only if a scheduled slot today has not been sent yet",
    )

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
