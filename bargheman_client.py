"""Client for Bargheman (bargheman.com / api.bargheman.com) bypassing system VPN/proxy."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import time
from typing import Any

import requests
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from jalali import to_english_digits

BASE_WEB_URL = "https://bargheman.com"
API_BASE_URL = "https://api.bargheman.com"


class AuthExpiredError(RuntimeError):
    """Raised when the saved Bargheman session is missing, expired, or rejected."""


class BarghemanApiError(RuntimeError):
    """Raised when the Bargheman API returns an unexpected error."""


@dataclass
class BarghemanSessionData:
    """Persisted authentication token extracted from Bargheman browser login."""

    token: str
    expires_at: str | None = None
    mobile: str | None = None
    saved_at: str | None = None

    def is_expired(self, now: datetime | None = None, skew_seconds: int = 60) -> bool:
        """Return True when the token has expired or is within skew_seconds of expiry."""
        if not self.token:
            return True
        if not self.expires_at:
            return False

        expiry = _parse_expiry(self.expires_at)
        if expiry is None:
            return False

        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        return current >= (expiry - timedelta(seconds=skew_seconds))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_file(cls, path: Path) -> BarghemanSessionData:
        if not path.exists():
            raise AuthExpiredError(
                f"Session file not found at {path}. Run 'python main.py login' first."
            )
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise AuthExpiredError(f"Failed to read session file {path}: {exc}") from exc

        token = raw.get("token") or raw.get("_token")
        if not token:
            raise AuthExpiredError("Session file does not contain an auth token.")
        return cls(
            token=str(token),
            expires_at=raw.get("expires_at") or raw.get("_tokenExpirationDate"),
            mobile=raw.get("mobile"),
            saved_at=raw.get("saved_at"),
        )

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )


def _parse_expiry(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp or epoch seconds/milliseconds into UTC datetime."""
    if isinstance(value, (int, float)):
        ts = value / 1000.0 if value > 1e12 else float(value)
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.isdigit():
        num = int(text)
        ts = num / 1000.0 if num > 1e12 else float(num)
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _extract_user_from_storage(raw_user: str | None) -> BarghemanSessionData | None:
    """Parse Bargheman's localStorage 'user' payload into BarghemanSessionData."""
    if not raw_user:
        return None
    try:
        data = json.loads(raw_user)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    token = data.get("_token") or data.get("token")
    if not token:
        return None
    user_info = data.get("userInfo") if isinstance(data.get("userInfo"), dict) else {}
    return BarghemanSessionData(
        token=str(token),
        expires_at=data.get("_tokenExpirationDate"),
        mobile=user_info.get("mobile"),
        saved_at=datetime.now(timezone.utc).isoformat(),
    )


def login_via_browser(
    session_path: Path,
    browser_channel: str = "msedge",
    timeout_seconds: int = 300,
) -> BarghemanSessionData:
    """Open Bargheman login page without proxy and save the auth token once logged in."""
    channels_to_try = [browser_channel]
    for fallback in ("msedge", "chrome", None):
        if fallback not in channels_to_try:
            channels_to_try.append(fallback)

    with sync_playwright() as p:
        browser = None
        last_error: Exception | None = None
        for channel in channels_to_try:
            try:
                launch_kwargs: dict[str, Any] = {
                    "headless": False,
                    "args": ["--no-proxy-server"],
                }
                if channel:
                    launch_kwargs["channel"] = channel
                browser = p.chromium.launch(**launch_kwargs)
                break
            except PlaywrightError as exc:
                last_error = exc

        if browser is None:
            raise BarghemanApiError(
                f"Could not launch a browser for Bargheman login: {last_error}"
            )

        try:
            context = browser.new_context(locale="fa-IR")
            page = context.new_page()
            page.goto(f"{BASE_WEB_URL}/auth", wait_until="domcontentloaded", timeout=30000)

            deadline = time.monotonic() + timeout_seconds
            while time.monotonic() < deadline:
                if page.is_closed():
                    raise BarghemanApiError("Browser window was closed before login finished.")
                try:
                    raw_user = page.evaluate("() => window.localStorage.getItem('user')")
                except PlaywrightError:
                    raw_user = None
                session_data = _extract_user_from_storage(raw_user)
                if session_data and not session_data.is_expired():
                    session_data.save(session_path)
                    return session_data
                time.sleep(0.75)

            raise BarghemanApiError(
                f"Login timed out after {timeout_seconds} seconds."
            )
        finally:
            try:
                browser.close()
            except PlaywrightError:
                pass


def _extract_api_error(resp: requests.Response, path: str) -> str:
    """Extract a readable error message from a Bargheman HTTP error response."""
    try:
        body = resp.json()
    except ValueError:
        return f"Bargheman API error HTTP {resp.status_code} on {path}: {resp.text[:300]}"

    if isinstance(body, dict):
        errors = body.get("error")
        if isinstance(errors, list) and errors:
            msgs = [
                str(err.get("ErrorMsg")).strip()
                for err in errors
                if isinstance(err, dict) and err.get("ErrorMsg")
            ]
            if msgs:
                return " / ".join(msgs)
        if body.get("message"):
            return str(body["message"]).strip()
    return f"Bargheman API error HTTP {resp.status_code} on {path}"


class BarghemanClient:
    """HTTP client for Bargheman API that explicitly bypasses OS/env proxies."""

    def __init__(self, session_data: BarghemanSessionData, timeout: int = 20) -> None:
        self.session_data = session_data
        self.timeout = timeout
        self.http = requests.Session()
        # Critical on systems with VPN proxy (e.g. 127.0.0.1:10808): Bargheman requires direct IP.
        self.http.trust_env = False
        self.http.proxies = {}
        self.http.headers.update(
            {
                "Accept": "application/json, text/plain, */*",
                "Content-Type": "application/json; charset=utf-8",
                "Origin": BASE_WEB_URL,
                "Referer": f"{BASE_WEB_URL}/",
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
            }
        )

    def _request(
        self,
        method: str,
        path: str,
        json_body: dict[str, Any] | None = None,
        retries: int = 2,
        retry_delay: float = 2.0,
    ) -> dict[str, Any]:
        if self.session_data.is_expired():
            raise AuthExpiredError("Saved Bargheman token has expired.")

        url = f"{API_BASE_URL}{path}"
        headers = {"Authorization": f"Bearer {self.session_data.token}"}
        last_error: BarghemanApiError | None = None

        for attempt in range(retries + 1):
            try:
                resp = self.http.request(
                    method=method,
                    url=url,
                    json=json_body,
                    headers=headers,
                    timeout=self.timeout,
                )
            except requests.RequestException as exc:
                last_error = BarghemanApiError(f"Network error calling {path}: {exc}")
                if attempt < retries:
                    time.sleep(retry_delay)
                    continue
                raise last_error from exc

            if resp.status_code in (401, 403):
                raise AuthExpiredError(
                    f"Bargheman rejected the session token (HTTP {resp.status_code})."
                )

            if resp.status_code >= 400:
                last_error = BarghemanApiError(_extract_api_error(resp, path))
                if attempt < retries and resp.status_code in (400, 429, 500, 502, 503, 504):
                    time.sleep(retry_delay)
                    continue
                raise last_error

            try:
                data = resp.json()
            except ValueError as exc:
                raise BarghemanApiError(
                    f"Invalid JSON from {path}: {resp.text[:300]}"
                ) from exc

            if isinstance(data, dict) and data.get("status") in (401, 403):
                raise AuthExpiredError(f"Bargheman API returned auth failure on {path}.")

            return data if isinstance(data, dict) else {"data": data}

        assert last_error is not None
        raise last_error

    def get_user_bills(self) -> list[dict[str, str]]:
        """Fetch saved electricity bills from the logged-in user's Bargheman account."""
        payload = self._request("GET", "/api/ebills/GetBills")
        data = payload.get("data")
        if isinstance(data, dict):
            items = data.get("bill_data") or []
        elif isinstance(data, list):
            items = data
        else:
            items = []

        bills: list[dict[str, str]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            bill_id = item.get("bill_identifier") or item.get("bill_id")
            if not bill_id:
                continue
            bills.append(
                {
                    "bill_id": to_english_digits(str(bill_id).strip()),
                    "title": str(item.get("bill_title") or bill_id).strip(),
                }
            )
        return bills

    def get_planned_blackouts(
        self, bill_id: str, from_date: str, to_date: str
    ) -> list[dict[str, Any]]:
        """Fetch planned blackouts between Jalali YYYY/MM/DD dates for a bill_id."""
        payload = self._request(
            "POST",
            "/api/ebills/PlannedBlackoutsReport",
            json_body={
                "bill_id": to_english_digits(str(bill_id).strip()),
                "from_date": to_english_digits(from_date),
                "to_date": to_english_digits(to_date),
            },
        )
        rows = payload.get("data")
        return rows if isinstance(rows, list) else []

    def get_current_blackouts(self, bill_id: str, date_str: str) -> list[dict[str, Any]]:
        """Fetch current/unplanned blackouts for a Jalali YYYY/MM/DD date."""
        payload = self._request(
            "POST",
            "/api/ebills/BlackoutsReport",
            json_body={
                "bill_id": to_english_digits(str(bill_id).strip()),
                "date": to_english_digits(date_str),
            },
        )
        rows = payload.get("data")
        return rows if isinstance(rows, list) else []
