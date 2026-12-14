"""Google Calendar OAuth 2.0 and Calendar REST API v3 client.

Uses standard OAuth 2.0 Authorization Code flow over httpx (zero heavy SDKs) with
minimal read-only scope (`calendar.readonly`) and automatic refresh-token rotation.
"""

from __future__ import annotations

import calendar
import json
import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

import httpx

from scheduled_print.config import AppConfig, CalendarFeedConfig
from scheduled_print.models import CalendarEvent

logger = logging.getLogger(__name__)

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_CALENDAR_API = "https://www.googleapis.com/calendar/v3"
GOOGLE_SCOPE = "https://www.googleapis.com/auth/calendar.readonly"


class GoogleAuthError(RuntimeError):
    """Raised when Google OAuth credentials or tokens are missing or invalid."""


@dataclass(frozen=True)
class GoogleCalendarSummary:
    """Metadata for a single calendar from the user's Google account."""

    calendar_id: str
    summary: str
    primary: bool = False
    background_color: str | None = None
    access_role: str | None = None


def resolve_token_path(config: AppConfig) -> Path:
    """Return path where Google OAuth tokens are persisted."""
    if config.google_auth.token_path:
        return Path(config.google_auth.token_path)
    if config.page.archive_dir:
        return Path(config.page.archive_dir) / "google_tokens.json"
    return Path("output/google_tokens.json")


def load_tokens(token_path: Path) -> dict[str, Any] | None:
    if not token_path.exists():
        return None
    try:
        data = json.loads(token_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def save_tokens(token_path: Path, tokens: dict[str, Any]) -> None:
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(json.dumps(tokens, indent=2), encoding="utf-8")


def delete_tokens(token_path: Path) -> None:
    if token_path.exists():
        token_path.unlink()


def build_google_auth_url(
    *,
    client_id: str,
    redirect_uri: str,
    state: str,
) -> str:
    """Build the Google OAuth 2.0 consent URL requesting offline refresh access."""
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": GOOGLE_SCOPE,
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
    }
    return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"


def exchange_code_for_tokens(
    *,
    client_id: str,
    client_secret: str,
    redirect_uri: str,
    code: str,
    token_path: Path,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Exchange an OAuth authorization code for access + refresh tokens and save them."""
    owns = http_client is None
    client = http_client or httpx.Client(timeout=20.0)
    try:
        resp = client.post(
            GOOGLE_TOKEN_URL,
            data={
                "code": code,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
        )
        data = resp.json()
        if resp.status_code >= 400 or "access_token" not in data:
            detail = data.get("error_description") or data.get("error") or resp.text
            raise GoogleAuthError(f"Google token exchange failed: {detail}")

        existing = load_tokens(token_path) or {}
        now = time.time()
        stored = {
            "access_token": data["access_token"],
            "refresh_token": data.get("refresh_token") or existing.get("refresh_token"),
            "expires_at": now + float(data.get("expires_in", 3600)) - 60,
            "scope": data.get("scope", GOOGLE_SCOPE),
            "token_type": data.get("token_type", "Bearer"),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        save_tokens(token_path, stored)
        return stored
    finally:
        if owns:
            client.close()


def get_valid_access_token(
    config: AppConfig,
    http_client: httpx.Client | None = None,
) -> str:
    """Return a valid Google access token, refreshing automatically via refresh_token."""
    if not config.google_auth.is_configured:
        raise GoogleAuthError(
            "Google OAuth Client ID and Client Secret are not configured."
        )

    token_path = resolve_token_path(config)
    tokens = load_tokens(token_path)
    if not tokens:
        raise GoogleAuthError(
            "Google account is not connected yet. Connect it in the Configuration page."
        )

    access_token = tokens.get("access_token")
    expires_at = float(tokens.get("expires_at", 0))
    if access_token and time.time() < expires_at:
        return str(access_token)

    refresh_token = tokens.get("refresh_token")
    if not refresh_token:
        raise GoogleAuthError(
            "Google access token expired and no refresh token is stored. "
            "Please reconnect your Google account."
        )

    owns = http_client is None
    client = http_client or httpx.Client(timeout=20.0)
    try:
        resp = client.post(
            GOOGLE_TOKEN_URL,
            data={
                "client_id": config.google_auth.client_id,
                "client_secret": config.google_auth.client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
        )
        data = resp.json()
        if resp.status_code >= 400 or "access_token" not in data:
            detail = data.get("error_description") or data.get("error") or resp.text
            raise GoogleAuthError(f"Google token refresh failed: {detail}")

        tokens["access_token"] = data["access_token"]
        tokens["expires_at"] = time.time() + float(data.get("expires_in", 3600)) - 60
        tokens["updated_at"] = datetime.now(timezone.utc).isoformat()
        save_tokens(token_path, tokens)
        return str(tokens["access_token"])
    finally:
        if owns:
            client.close()


def list_google_calendars(
    config: AppConfig,
    http_client: httpx.Client | None = None,
) -> list[GoogleCalendarSummary]:
    """List all calendars accessible by the connected Google account."""
    access_token = get_valid_access_token(config, http_client=http_client)
    owns = http_client is None
    client = http_client or httpx.Client(timeout=20.0)
    try:
        resp = client.get(
            f"{GOOGLE_CALENDAR_API}/users/me/calendarList",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if resp.status_code >= 400:
            raise GoogleAuthError(
                f"Failed to list Google calendars (HTTP {resp.status_code}): {resp.text}"
            )
        items = resp.json().get("items", [])
        calendars: list[GoogleCalendarSummary] = []
        for item in items:
            cal_id = item.get("id")
            if not cal_id:
                continue
            calendars.append(
                GoogleCalendarSummary(
                    calendar_id=str(cal_id),
                    summary=str(item.get("summaryOverride") or item.get("summary") or cal_id),
                    primary=bool(item.get("primary", False)),
                    background_color=item.get("backgroundColor"),
                    access_role=item.get("accessRole"),
                )
            )
        # Put primary calendar first, then sort alphabetically
        calendars.sort(key=lambda c: (0 if c.primary else 1, c.summary.lower()))
        return calendars
    finally:
        if owns:
            client.close()


def _parse_google_dt(dt_obj: dict[str, Any], tz: ZoneInfo) -> tuple[datetime, bool]:
    if "dateTime" in dt_obj:
        raw = str(dt_obj["dateTime"])
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        parsed = datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=tz), False
        return parsed.astimezone(tz), False

    raw_date = str(dt_obj["date"])
    d = date.fromisoformat(raw_date)
    return datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=tz), True


def fetch_google_events(
    config: AppConfig,
    feed: CalendarFeedConfig,
    year: int,
    month: int,
    http_client: httpx.Client | None = None,
) -> list[CalendarEvent]:
    """Fetch expanded occurrences for (year, month) from a private Google Calendar."""
    if not feed.calendar_id:
        raise ValueError(f"Google feed {feed.name!r} is missing calendar_id.")

    access_token = get_valid_access_token(config, http_client=http_client)
    tz = config.tzinfo
    _, days_in_month = calendar.monthrange(year, month)
    first_day = date(year, month, 1)
    last_day = date(year, month, days_in_month)

    time_min = (datetime(year, month, 1, 0, 0, 0, tzinfo=tz) - timedelta(days=1)).astimezone(
        timezone.utc
    )
    time_max = (
        datetime(year, month, days_in_month, 23, 59, 59, tzinfo=tz) + timedelta(days=1)
    ).astimezone(timezone.utc)

    cal_id_encoded = quote(feed.calendar_id, safe="")
    url = f"{GOOGLE_CALENDAR_API}/calendars/{cal_id_encoded}/events"
    color = feed.color or "#0095D9"

    owns = http_client is None
    client = http_client or httpx.Client(timeout=feed.timeout_seconds)
    events: list[CalendarEvent] = []
    page_token: str | None = None

    try:
        while True:
            params: dict[str, Any] = {
                "singleEvents": "true",
                "orderBy": "startTime",
                "timeMin": time_min.isoformat().replace("+00:00", "Z"),
                "timeMax": time_max.isoformat().replace("+00:00", "Z"),
                "maxResults": 250,
            }
            if page_token:
                params["pageToken"] = page_token

            resp = client.get(
                url,
                params=params,
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=feed.timeout_seconds,
            )
            if resp.status_code >= 400:
                raise GoogleAuthError(
                    f"Google Calendar API error ({resp.status_code}): {resp.text}"
                )
            payload = resp.json()

            for item in payload.get("items", []):
                if str(item.get("status", "")).lower() == "cancelled":
                    continue
                start_raw = item.get("start")
                if not isinstance(start_raw, dict):
                    continue
                start_dt, all_day = _parse_google_dt(start_raw, tz)

                end_raw = item.get("end")
                if isinstance(end_raw, dict) and ("dateTime" in end_raw or "date" in end_raw):
                    end_dt, _ = _parse_google_dt(end_raw, tz)
                else:
                    end_dt = start_dt + timedelta(days=1) if all_day else start_dt

                if end_dt < start_dt:
                    end_dt = start_dt

                ev = CalendarEvent(
                    title=(str(item.get("summary") or "").strip() or "(Untitled event)"),
                    start=start_dt,
                    end=end_dt,
                    all_day=all_day,
                    calendar_name=feed.name,
                    color=color,
                    highlight=feed.highlight,
                    include_in_recap=feed.include_in_recap,
                    location=(str(item.get("location") or "").strip() or None),
                    description=(str(item.get("description") or "").strip() or None),
                )
                if ev.end_date_inclusive < first_day or ev.start_date > last_day:
                    continue
                events.append(ev)

            page_token = payload.get("nextPageToken")
            if not page_token:
                break
        return events
    finally:
        if owns:
            client.close()
