# ⚡ Bargheman Telegram Outage Bot

[🇮🇷 راهنمای کامل فارسی (README.fa.md)](README.fa.md)

A lightweight Python automation tool that fetches daily planned and current power outages from **Bargheman** (`bargheman.com`) and posts formatted Persian reports to a **Telegram channel** on a schedule.

Built specifically for environments where **Bargheman requires a direct Iranian IP (no VPN/proxy)** while **Telegram Bot API requires a local proxy/VPN**.

---

## ✨ Key Features

- **Split-network routing:**
  - `BarghemanClient` disables environment/OS proxies (`trust_env = False`), and browser login launches with `--no-proxy-server`, connecting directly to `bargheman.com` / `api.bargheman.com`.
  - `TelegramNotifier` supports an explicit proxy (e.g. `http://127.0.0.1:10808`), `"system"` proxy, or direct connection (`""`).
- **One-time OTP browser login:** Opens `bargheman.com/auth` once, waits for you to complete phone + captcha + OTP login, and saves the JWT token locally to `session.json`.
- **Automatic expiry notification:** If your saved token expires or returns `401`/`403`, the bot sends an alert to your Telegram channel reminding you to re-run `login.bat`.
- **Resilient multi-bill handling & "My Messages" fallback:** Automatically fetches all bills saved in your account (or uses custom titles in `config.json`), retries transient regional utility errors (`HTTP 400`), and isolates failures per bill. When the main blackout endpoint fails, it automatically checks Bargheman's **My Messages** (`/api/notifications`) by bill ID for any planned-blackout notices and keeps retrying silently until the main service recovers.
- **Pure-Python Jalali dates:** Zero external Persian calendar dependencies (`jalali.py`).
- **Hibernate-friendly Windows Task Scheduler setup:** `setup_task.ps1` runs silently via `pythonw.exe` with `--if-due` and `state.json` tracking across daily triggers, user logon, and a 10-minute catch-up check so missed runs while hibernating or offline are delivered once without duplicates.

---

## 🧭 Workflow

```mermaid
flowchart TD
    L1["One-time login: login.bat / python main.py login"] --> L2["Open browser with --no-proxy-server to bargheman.com/auth"]
    L2 --> L3["User completes mobile + captcha + OTP login"]
    L3 --> L4["Save JWT token to session.json"]

    S1["Scheduled Run (e.g. 08:00 & 19:00 via Task Scheduler)"] --> R1["python main.py run"]
    R1 --> R2["Load config.json & compute Jalali date range"]
    R2 --> R3{"Is session.json token valid?"}

    R3 -- "Expired / 401 / 403" --> E1["Send re-login alert to Telegram via proxy"]
    R3 -- "Valid" --> B1["Direct no-proxy requests (trust_env=False) to api.bargheman.com"]
    B1 --> B2["Fetch PlannedBlackoutsReport & BlackoutsReport per bill (with retries)"]
    B2 --> T1["Format Persian HTML report"]
    T1 --> T2["Send via Telegram proxy to api.telegram.org (with retries)"]
    T2 --> T3["Publish to Telegram channel & log to logs/bot.log"]
```

---

## 📦 Prerequisites

- **Python 3.10+** added to `PATH`
- **Microsoft Edge** or **Google Chrome** installed (used by Playwright during the one-time login; alternatively run `playwright install chromium`)

---

## 🚀 Setup Guide

### 1. Clone the Repository

```bash
git clone https://github.com/AlirezaLashkar/bargheman-telegram-bot.git
cd bargheman-telegram-bot
```

### 2. Install Dependencies

```bash
pip install -r requirements.txt
```

### 3. Create a Telegram Bot & Channel

1. Message [@BotFather](https://t.me/BotFather) on Telegram, run `/newbot`, and copy the **Bot Token**.
2. Create (or open) your Telegram channel and add the bot as an **Administrator** with **Post Messages** permission.
3. Get your channel identifier:
   - Public channel: `@your_channel_username`
   - Private channel: forward a message from the channel to `@userinfobot` or `@RawDataBot` to get the numeric ID starting with `-100...`.

### 4. Configure `config.json`

Copy `config.example.json` to `config.json` and edit it:

```bash
copy config.example.json config.json
```

Configuration fields:

| Field | Description |
| --- | --- |
| `telegram_bot_token` | Bot token from `@BotFather` |
| `telegram_channel_id` | Target channel (`"@username"` or `"-100..."`) |
| `telegram_proxy` | Proxy URL for Telegram (`"http://127.0.0.1:10808"`), `"system"` to use OS proxy, or `""` for direct |
| `bill_ids` | Leave `[]` to fetch all bills on your Bargheman account automatically, or specify custom titles: `[{"bill_id": "1234567890123", "title": "Home"}]` |
| `days_ahead` | Number of days ahead to query planned outages (default: `5`) |
| `include_current_blackouts` | Also query `BlackoutsReport` for today's ongoing outages (`true`/`false`) |
| `send_when_empty` | Send daily summary even when zero outages are scheduled (`true`/`false`) |
| `run_times` | Daily execution times used by `setup_task.ps1` (default: `["08:00", "19:00"]`) |
| `bargheman_browser_channel` | Browser channel for one-time login (`"msedge"`, `"chrome"`, or `""`) |

### 5. Test Telegram, Log In Once, and Run

1. Verify Telegram connectivity:
   ```bash
   python main.py test-telegram
   ```
2. Run one-time Bargheman login (opens browser without proxy):
   ```bash
   login.bat
   ```
   Sign in with your mobile number, captcha, and OTP code. Once logged in, `session.json` is saved automatically and the browser closes.
3. Preview without posting (`--dry-run`) or run live:
   ```bash
   python main.py run --dry-run
   run.bat
   ```

### 6. Register Daily Windows Task Scheduler Job

Run PowerShell in the project folder:

```powershell
powershell -ExecutionPolicy Bypass -File .\setup_task.ps1
```

This creates the `BarghemanOutageNotifier` scheduled task for the times listed in `run_times`, plus logon and a silent 10-minute catch-up trigger using `--if-due` (`state.json` prevents duplicate posts). If your laptop was powered off or hibernating at a scheduled time, the missed slot is delivered automatically once your system wakes and network/proxy is ready.

---

## 🧪 Running Tests

```bash
python -m unittest discover -s tests -v
```

---

## 🔒 Security Notes

- **Never commit** `config.json`, `session.json`, `state.json`, or `logs/` — they contain your Telegram bot token, phone number, JWT token, local state, and electricity bill IDs. All of them are listed in `.gitignore`.
- Before pushing to GitHub, verify `git status` only tracks source/template files (`config.example.json`, `*.py`, `*.bat`, `*.ps1`, `README*.md`).

---

## 📄 License

This project is licensed under the [MIT License](LICENSE).
