"""Unit tests for Bargheman Telegram outage bot."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from bargheman_client import (
    AuthExpiredError,
    BarghemanClient,
    BarghemanSessionData,
    _extract_user_from_storage,
    collect_fallback_notifications,
    filter_upcoming_outages,
    is_outage_upcoming,
    merge_upcoming_outages,
    parse_blackout_notification,
)
from jalali import (
    TEHRAN_TZ,
    format_jalali,
    format_jalali_with_weekday,
    gregorian_to_jalali,
    jalali_to_gregorian,
    persian_weekday_from_jalali,
    to_english_digits,
    to_persian_digits,
)
from main import cmd_run, get_due_slot
from telegram_notifier import (
    BillOutageReport,
    TelegramNotifier,
    format_blackout_report,
    split_telegram_message,
)


class JalaliTests(unittest.TestCase):
    def test_known_dates(self) -> None:
        # 2026-03-21 is 1405/01/01 (Nowruz 1405)
        self.assertEqual(gregorian_to_jalali(2026, 3, 21), (1405, 1, 1))
        # 2026-12-12 is 1405/09/21
        self.assertEqual(format_jalali(date(2026, 12, 12)), "1405/09/21")
        # 2025-03-20 is 1403/12/30 (1403 leap year)
        self.assertEqual(gregorian_to_jalali(2025, 3, 20), (1403, 12, 30))

    def test_digit_conversions(self) -> None:
        self.assertEqual(to_persian_digits("1405/09/21"), "۱۴۰۵/۰۹/۲۱")
        self.assertEqual(to_english_digits("۱۲۳۴۵٦٧٨٩٠"), "1234567890")

    def test_jalali_to_gregorian_roundtrip_and_weekday(self) -> None:
        start = date(2024, 1, 1)
        for offset in range(2000):
            g = start + timedelta(days=offset)
            jy, jm, jd = gregorian_to_jalali(g.year, g.month, g.day)
            self.assertEqual(jalali_to_gregorian(jy, jm, jd), (g.year, g.month, g.day))
        # 2026-12-25 is Friday (جمعه 1405/10/04), 2026-12-26 is Saturday (شنبه 1405/10/05)
        self.assertEqual(persian_weekday_from_jalali("1405/10/04"), "جمعه")
        self.assertEqual(format_jalali_with_weekday("1405/10/05"), "شنبه ۱۴۰۵/۱۰/۰۵")
        self.assertEqual(format_jalali_with_weekday("۱۴۰۵/۱۰/۰۶"), "یک‌شنبه ۱۴۰۵/۱۰/۰۶")


class SessionAndProxyTests(unittest.TestCase):
    def test_extract_user_from_storage(self) -> None:
        future = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
        raw = json.dumps(
            {
                "userInfo": {"mobile": "09120000000"},
                "_token": "jwt.abc.xyz",
                "_tokenExpirationDate": future,
            }
        )
        session = _extract_user_from_storage(raw)
        self.assertIsNotNone(session)
        assert session is not None
        self.assertEqual(session.token, "jwt.abc.xyz")
        self.assertEqual(session.mobile, "09120000000")
        self.assertFalse(session.is_expired())

    def test_expired_token(self) -> None:
        past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        session = BarghemanSessionData(token="tok", expires_at=past)
        self.assertTrue(session.is_expired())

    def test_bargheman_client_disables_proxy(self) -> None:
        session = BarghemanSessionData(token="tok")
        client = BarghemanClient(session)
        self.assertFalse(client.http.trust_env)
        self.assertEqual(client.http.proxies, {})

    def test_telegram_notifier_uses_configured_proxy(self) -> None:
        notifier = TelegramNotifier("123:ABC", "@test", proxy_url="http://127.0.0.1:10808")
        self.assertFalse(notifier.http.trust_env)
        self.assertEqual(
            notifier.http.proxies,
            {"http": "http://127.0.0.1:10808", "https": "http://127.0.0.1:10808"},
        )

    def test_telegram_notifier_retries_network_error(self) -> None:
        import requests

        notifier = TelegramNotifier("123:ABC", "@test", proxy_url="http://127.0.0.1:10808")
        ok_resp = MagicMock(status_code=200)
        ok_resp.json.return_value = {"ok": True}
        with patch.object(
            notifier.http,
            "post",
            side_effect=[requests.ConnectionError("proxy starting"), ok_resp],
        ) as mock_post:
            with patch("telegram_notifier.time.sleep"):
                notifier.send_message("hello", retries=2, retry_delay=0.1)
        self.assertEqual(mock_post.call_count, 2)

    def test_client_raises_auth_expired_on_401(self) -> None:
        session = BarghemanSessionData(token="tok")
        client = BarghemanClient(session)
        mock_resp = MagicMock(status_code=401, text="Unauthorized")
        with patch.object(client.http, "request", return_value=mock_resp):
            with self.assertRaises(AuthExpiredError):
                client.get_user_bills()

    def test_client_retries_transient_400_and_succeeds(self) -> None:
        session = BarghemanSessionData(token="tok")
        client = BarghemanClient(session)
        err_resp = MagicMock(
            status_code=400,
            text='{"error":[{"ErrorMsg":"خطا در دریافت اطلاعات"}]}',
        )
        err_resp.json.return_value = {"error": [{"ErrorMsg": "خطا در دریافت اطلاعات"}]}
        ok_resp = MagicMock(status_code=200)
        ok_resp.json.return_value = {"data": []}
        with patch.object(client.http, "request", side_effect=[err_resp, ok_resp]) as req:
            with patch("bargheman_client.time.sleep"):
                rows = client.get_planned_blackouts("123", "1405/09/21", "1405/09/26")
        self.assertEqual(rows, [])
        self.assertEqual(req.call_count, 2)


class FormatterAndRunTests(unittest.TestCase):
    def test_format_with_and_without_outages(self) -> None:
        reports = [
            BillOutageReport(
                bill_id="1234567890123",
                title="خانه",
                planned=[
                    {
                        "outage_date": "1405/09/22",
                        "outage_time": "10:00",
                        "outage_stop_time": "12:00",
                        "reason_outage": "مدیریت بار",
                        "address": "خیابان ولیعصر <کوچه اول>",
                        "outage_number": "998877",
                    }
                ],
                current=[],
            ),
            BillOutageReport(
                bill_id="9876543210987",
                title="دفتر",
                planned=[],
                current=[],
            ),
        ]
        msg = format_blackout_report(
            reports,
            today=date(2026, 12, 12),
            from_date="1405/09/21",
            to_date="1405/09/26",
        )
        self.assertIn("خانه", msg)
        self.assertIn("مدیریت بار", msg)
        self.assertIn("یک‌شنبه ۱۴۰۵/۰۹/۲۲", msg)
        self.assertIn("&lt;کوچه اول&gt;", msg)
        self.assertIn("خاموشی برنامه‌ریزی‌شده‌ای ثبت نشده است", msg)

    def test_split_long_message(self) -> None:
        lines = [f"خط شماره {i}" for i in range(50)]
        chunks = split_telegram_message("\n".join(lines), max_len=120)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 120)

    def test_cmd_run_sends_auth_alert_when_session_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg_path = tmp_dir / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "telegram_bot_token": "123:ABC",
                        "telegram_channel_id": "@mychannel",
                        "telegram_proxy": "http://127.0.0.1:10808",
                    }
                ),
                encoding="utf-8",
            )
            args = MagicMock(
                config=str(cfg_path),
                session=str(tmp_dir / "missing_session.json"),
                state=str(tmp_dir / "state.json"),
                dry_run=False,
                if_due=False,
            )
            with patch("main.TelegramNotifier.send_message") as mock_send:
                rc = cmd_run(args, MagicMock())
                self.assertEqual(rc, 2)
                mock_send.assert_called_once()
                self.assertIn("منقضی", mock_send.call_args[0][0])

    def test_cmd_run_continues_when_one_bill_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg_path = tmp_dir / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "telegram_bot_token": "123:ABC",
                        "telegram_channel_id": "@mychannel",
                        "telegram_proxy": "http://127.0.0.1:10808",
                    }
                ),
                encoding="utf-8",
            )
            sess_path = tmp_dir / "session.json"
            sess_path.write_text(json.dumps({"token": "tok"}), encoding="utf-8")
            args = MagicMock(
                config=str(cfg_path),
                session=str(sess_path),
                state=str(tmp_dir / "state.json"),
                dry_run=False,
                if_due=False,
            )

            with patch("main.BarghemanClient.get_user_bills") as mock_bills, \
                 patch("main.BarghemanClient.get_planned_blackouts") as mock_planned, \
                 patch("main.BarghemanClient.get_current_blackouts") as mock_current, \
                 patch("main.BarghemanClient.get_notifications", return_value=[]), \
                 patch("main.TelegramNotifier.send_message") as mock_send:
                from bargheman_client import BarghemanApiError

                tomorrow_jalali = format_jalali(date.today() + timedelta(days=2))
                mock_bills.return_value = [
                    {"bill_id": "111", "title": "خانه"},
                    {"bill_id": "222", "title": "دفتر"},
                ]
                mock_planned.side_effect = [
                    [{"outage_date": tomorrow_jalali, "outage_time": "10:00", "address": "تهران"}],
                    BarghemanApiError("خطا در دریافت اطلاعات از شرکت توزیع برق"),
                ]
                mock_current.side_effect = [
                    BarghemanApiError("خطا"),
                    [],
                ]
                rc = cmd_run(args, MagicMock())
                self.assertEqual(rc, 0)
                mock_send.assert_called_once()
                sent_text = mock_send.call_args[0][0]
                self.assertIn("خانه", sent_text)
                self.assertIn("تهران", sent_text)
                self.assertIn("خطا در دریافت اطلاعات از شرکت توزیع برق", sent_text)

    def test_get_due_slot_catchup_and_dedup(self) -> None:
        run_times = ["08:00", "19:00"]
        before_morning = datetime(2026, 12, 13, 7, 45, tzinfo=TEHRAN_TZ)
        self.assertIsNone(get_due_slot(run_times, {"sent_slots": []}, now=before_morning))

        after_morning = datetime(2026, 12, 13, 8, 36, tzinfo=TEHRAN_TZ)
        self.assertEqual(
            get_due_slot(run_times, {"sent_slots": []}, now=after_morning),
            "2026-12-13_08:00",
        )
        self.assertIsNone(
            get_due_slot(run_times, {"sent_slots": ["2026-12-13_08:00"]}, now=after_morning)
        )

        after_evening = datetime(2026, 12, 13, 19, 10, tzinfo=TEHRAN_TZ)
        self.assertEqual(
            get_due_slot(run_times, {"sent_slots": ["2026-12-13_08:00"]}, now=after_evening),
            "2026-12-13_19:00",
        )

    def test_cmd_run_if_due_skips_when_already_sent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg_path = tmp_dir / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "telegram_bot_token": "123:ABC",
                        "telegram_channel_id": "@mychannel",
                        "run_times": ["08:00", "19:00"],
                    }
                ),
                encoding="utf-8",
            )
            state_path = tmp_dir / "state.json"
            today_str = datetime.now(TEHRAN_TZ).date().isoformat()
            state_path.write_text(
                json.dumps({"sent_slots": [f"{today_str}_08:00", f"{today_str}_19:00"]}),
                encoding="utf-8",
            )
            args = MagicMock(
                config=str(cfg_path),
                session=str(tmp_dir / "missing.json"),
                state=str(state_path),
                dry_run=False,
                if_due=True,
            )
            with patch("main.BarghemanSessionData.from_file") as mock_sess:
                rc = cmd_run(args, MagicMock())
                self.assertEqual(rc, 0)
                mock_sess.assert_not_called()

    def test_cmd_run_disruption_notice_sent_once_and_retries_until_recovered(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg_path = tmp_dir / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "telegram_bot_token": "123:ABC",
                        "telegram_channel_id": "@mychannel",
                        "run_times": ["00:00"],
                    }
                ),
                encoding="utf-8",
            )
            sess_path = tmp_dir / "session.json"
            sess_path.write_text(json.dumps({"token": "tok"}), encoding="utf-8")
            state_path = tmp_dir / "state.json"
            args = MagicMock(
                config=str(cfg_path),
                session=str(sess_path),
                state=str(state_path),
                dry_run=False,
                if_due=True,
            )

            from bargheman_client import BarghemanApiError

            with patch("main.BarghemanClient.get_user_bills") as mock_bills, \
                 patch("main.BarghemanClient.get_planned_blackouts") as mock_planned, \
                 patch("main.BarghemanClient.get_current_blackouts") as mock_current, \
                 patch("main.BarghemanClient.get_notifications") as mock_notif, \
                 patch("main.TelegramNotifier.send_message") as mock_send:
                mock_bills.return_value = [{"bill_id": "111", "title": "خانه"}]
                mock_planned.side_effect = BarghemanApiError("خطا در دریافت اطلاعات از شرکت توزیع برق")
                mock_current.side_effect = BarghemanApiError("خطا")
                mock_notif.return_value = [
                    {
                        "template_name": "planned_blackout_report",
                        "body": (
                            "شناسه قبض: 111\n"
                            "تاریخ احتمالی قطع برق: 1405/09/23\n"
                            "ساعت شروع قطع برق: 15\n"
                            "ساعت پایان قطع برق: 17\n"
                            "علت قطع برق: مدیریت انرژی"
                        ),
                    }
                ]

                # 1st attempt: sends disruption notice once with My Messages fallback and leaves slot pending
                rc1 = cmd_run(args, MagicMock())
                self.assertEqual(rc1, 1)
                self.assertEqual(mock_send.call_count, 1)
                self.assertIn("اختلال", mock_send.call_args[0][0])
                self.assertIn("پیام‌های من", mock_send.call_args[0][0])
                self.assertIn("۱۵:۰۰ تا ۱۷:۰۰", mock_send.call_args[0][0])

                # 2nd attempt while still down: retries API, does NOT spam disruption notice
                rc2 = cmd_run(args, MagicMock())
                self.assertEqual(rc2, 1)
                self.assertEqual(mock_send.call_count, 1)

                # 3rd attempt when Bargheman recovers: sends real report & marks slot sent
                mock_planned.side_effect = None
                mock_planned.return_value = []
                mock_current.side_effect = None
                mock_current.return_value = []
                rc3 = cmd_run(args, MagicMock())
                self.assertEqual(rc3, 0)
                self.assertEqual(mock_send.call_count, 2)
                self.assertIn("گزارش روزانه خاموشی برق من", mock_send.call_args[0][0])

                # 4th attempt: slot is now marked sent, skips completely
                rc4 = cmd_run(args, MagicMock())
                self.assertEqual(rc4, 0)
                self.assertEqual(mock_send.call_count, 2)

    def test_parse_and_collect_fallback_notifications(self) -> None:
        raw_items = [
            {
                "template_name": "winter_energy_conservation",
                "body": "شناسه قبض: 111\nپیام عمومی مدیریت مصرف",
                "created_at": "2026-12-13T10:00:00Z",
            },
            {
                "template_name": "planned_blackout_report",
                "body": (
                    "شرکت توزیع نیروی برق: توزیع برق نمونه\n"
                    "منطقه/امور برق: منطقه ۱\n"
                    "شناسه قبض: 111\n"
                    "تاریخ احتمالی قطع برق: 1405/09/23\n"
                    "ساعت شروع قطع برق: 15:00\n"
                    "ساعت پایان قطع برق: 17:00\n"
                    "علت قطع برق: مدیریت انرژی"
                ),
                "created_at": "2026-12-13T11:45:00Z",
            },
            {
                "template_name": "planned_blackout_report",
                "body": (
                    "شرکت توزیع نیروی برق: تهران بزرگ\n"
                    "منطقه/امور برق: فارابی\n"
                    "شناسه قبض: 222\n"
                    "تاریخ احتمالی قطع برق: 1405/09/21\n"
                    "ساعت شروع قطع برق: 13\n"
                    "ساعت پایان قطع برق: 15\n"
                    "علت قطع برق: مدیریت انرژی"
                ),
                "created_at": "2026-12-11T09:00:00Z",
            },
        ]
        self.assertIsNone(parse_blackout_notification(raw_items[0]))
        grouped = collect_fallback_notifications(raw_items, ["111", "222"], from_date="1405/09/22")
        self.assertEqual(len(grouped["111"]["upcoming"]), 1)
        self.assertEqual(grouped["111"]["upcoming"][0]["outage_date"], "1405/09/23")
        self.assertEqual(grouped["222"]["upcoming"], [])
        self.assertIsNotNone(grouped["222"]["latest_past"])
        self.assertEqual(grouped["222"]["latest_past"]["outage_time"], "13:00")

    def test_merge_upcoming_outages_and_cache_preserved_on_failure(self) -> None:
        cached = [
            {
                "outage_date": "1405/09/22",
                "outage_time": "09:00",
                "outage_stop_time": "11:00",
                "address": "قدیمی",
            },
            {
                "outage_date": "1405/09/25",
                "outage_time": "15:00",
                "outage_stop_time": "17:00",
                "reason_outage": "سرویس و نگهداری شبکه",
                "address": "آدرس کامل کش‌شده",
                "outage_number": "405992528972",
            },
        ]
        notifs = [
            {
                "outage_date": "1405/09/25",
                "outage_time": "15:00",
                "outage_stop_time": "17:00",
                "reason_outage": "سرویس و نگهداری شبکه",
                "address": "توزیع برق — منطقه ۱",
            },
            {
                "outage_date": "1405/09/26",
                "outage_time": "10:00",
                "outage_stop_time": "12:00",
                "reason_outage": "مدیریت انرژی",
                "address": "توزیع برق — منطقه ۱",
            },
        ]
        merged = merge_upcoming_outages(cached, notifs, from_date="1405/09/24")
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0]["address"], "آدرس کامل کش‌شده")
        self.assertEqual(merged[1]["outage_date"], "1405/09/26")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg_path = tmp_dir / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "telegram_bot_token": "123:ABC",
                        "telegram_channel_id": "@mychannel",
                        "run_times": ["00:00"],
                    }
                ),
                encoding="utf-8",
            )
            sess_path = tmp_dir / "session.json"
            sess_path.write_text(json.dumps({"token": "tok"}), encoding="utf-8")
            state_path = tmp_dir / "state.json"
            args = MagicMock(
                config=str(cfg_path),
                session=str(sess_path),
                state=str(state_path),
                dry_run=False,
                if_due=False,
            )

            from bargheman_client import BarghemanApiError

            with patch("main.BarghemanClient.get_user_bills") as mock_bills, \
                 patch("main.BarghemanClient.get_planned_blackouts") as mock_planned, \
                 patch("main.BarghemanClient.get_current_blackouts") as mock_current, \
                 patch("main.BarghemanClient.get_notifications", return_value=[]), \
                 patch("main.TelegramNotifier.send_message") as mock_send:
                mock_bills.return_value = [{"bill_id": "630", "title": "دفتر"}]
                mock_planned.return_value = [
                    {
                        "outage_date": "1405/09/25",
                        "outage_time": "15:00",
                        "outage_stop_time": "17:00",
                        "reason_outage": "سرویس و نگهداری شبکه",
                        "address": "آدرس کامل کش‌شده",
                        "outage_number": "405992528972",
                    }
                ]
                mock_current.return_value = []
                # Run 1 succeeds and caches 1405/09/25
                with patch("main.tehran_today", return_value=date(2026, 12, 14)):
                    self.assertEqual(cmd_run(args, MagicMock()), 0)

                # Run 2 on next day fails; cached 1405/09/25 must still appear!
                mock_planned.side_effect = BarghemanApiError(
                    "Network error calling /api/ebills/PlannedBlackoutsReport: Read timed out."
                )
                with patch("main.tehran_today", return_value=date(2026, 12, 15)):
                    self.assertEqual(cmd_run(args, MagicMock()), 1)

                sent = mock_send.call_args[0][0]
                self.assertIn("۱۴۰۵/۰۹/۲۵", sent)
                self.assertIn("آدرس کامل کش‌شده", sent)

    def test_cmd_run_skips_when_lock_held(self) -> None:
        from main import _acquire_run_lock

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg_path = tmp_dir / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "telegram_bot_token": "123:ABC",
                        "telegram_channel_id": "@mychannel",
                    }
                ),
                encoding="utf-8",
            )
            state_path = tmp_dir / "state.json"
            args = MagicMock(
                config=str(cfg_path),
                session=str(tmp_dir / "session.json"),
                state=str(state_path),
                dry_run=False,
                if_due=False,
            )
            with _acquire_run_lock(state_path.with_suffix(".lock")) as first_lock:
                self.assertTrue(first_lock)
                with patch("main.BarghemanSessionData.from_file") as mock_sess:
                    rc = cmd_run(args, MagicMock())
                    self.assertEqual(rc, 0)
                    mock_sess.assert_not_called()

    def test_filter_upcoming_outages_excludes_past_today_and_keeps_active_or_future(self) -> None:
        # 2026-12-25 19:01 Tehran == 1405/10/04 19:01
        now = datetime(2026, 12, 25, 19, 1, tzinfo=TEHRAN_TZ)
        items = [
            {
                "outage_date": "1405/10/04",
                "outage_time": "09:00",
                "outage_stop_time": "11:00",
                "outage_number": "past_today_1",
            },
            {
                "outage_date": "1405/10/04",
                "outage_time": "۱۳:۰۰",
                "outage_stop_time": "۱۵:۰۰",
                "outage_number": "past_today_2",
            },
            {
                "outage_date": "1405/10/04",
                "outage_time": "18:30",
                "outage_stop_time": "20:30",
                "outage_number": "active_now",
            },
            {
                "outage_date": "1405/10/05",
                "outage_time": "11:00",
                "outage_stop_time": "13:00",
                "outage_number": "tomorrow",
            },
        ]
        filtered = filter_upcoming_outages(items, now=now)
        self.assertEqual([x["outage_number"] for x in filtered], ["active_now", "tomorrow"])
        self.assertFalse(
            is_outage_upcoming(
                {"outage_date": "1405/10/03", "outage_time": "22:00", "outage_stop_time": "23:59"},
                now=now,
            )
        )


if __name__ == "__main__":
    unittest.main()
