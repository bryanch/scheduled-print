"""Unit tests for Google Calendar OAuth 2.0 and Calendar API v3 client."""

from __future__ import annotations

import json
import time
from datetime import date
from pathlib import Path

import httpx

from scheduled_print.config import AppConfig, CalendarFeedConfig, GoogleAuthConfig
from scheduled_print.google_auth import (
    build_google_auth_url,
    exchange_code_for_tokens,
    fetch_google_events,
    list_google_calendars,
)


def test_build_google_auth_url_contains_offline_readonly_scope() -> None:
    url = build_google_auth_url(
        client_id="cid-123",
        redirect_uri="http://localhost:8080/api/auth/google/callback",
        state="state-xyz",
    )
    assert "client_id=cid-123" in url
    assert "access_type=offline" in url
    assert "prompt=consent" in url
    assert "calendar.readonly" in url
    assert "state=state-xyz" in url


def test_exchange_refresh_list_and_fetch_google_events(tmp_path: Path) -> None:
    token_path = tmp_path / "google_tokens.json"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            body = request.content.decode("utf-8")
            if "grant_type=authorization_code" in body:
                return httpx.Response(
                    200,
                    json={
                        "access_token": "tok-initial",
                        "refresh_token": "ref-abc",
                        "expires_in": 3600,
                    },
                )
            if "grant_type=refresh_token" in body:
                return httpx.Response(
                    200,
                    json={"access_token": "tok-refreshed", "expires_in": 3600},
                )
        if request.url.path.endswith("/users/me/calendarList"):
            assert request.headers["authorization"] == "Bearer tok-refreshed"
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "bryan@example.com",
                            "summary": "Personal",
                            "primary": True,
                            "backgroundColor": "#0095d9",
                        }
                    ]
                },
            )
        if request.url.path.endswith("/events"):
            assert request.headers["authorization"] == "Bearer tok-refreshed"
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "summary": "Private Dentist",
                            "start": {"dateTime": "2027-01-14T10:30:00-08:00"},
                            "end": {"dateTime": "2027-01-14T11:30:00-08:00"},
                            "location": "Main St Clinic",
                        },
                        {
                            "summary": "Family Ski Trip",
                            "start": {"date": "2027-01-20"},
                            "end": {"date": "2027-01-22"},
                        },
                        {
                            "summary": "Cancelled Meeting",
                            "status": "cancelled",
                            "start": {"date": "2027-01-10"},
                            "end": {"date": "2027-01-11"},
                        },
                    ]
                },
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        stored = exchange_code_for_tokens(
            client_id="cid",
            client_secret="csec",
            redirect_uri="http://localhost:8080/api/auth/google/callback",
            code="auth-code-1",
            token_path=token_path,
            http_client=http_client,
        )
        assert stored["refresh_token"] == "ref-abc"

        # Force token expiry to verify automatic refresh
        stored["expires_at"] = time.time() - 10
        token_path.write_text(json.dumps(stored), encoding="utf-8")

        cfg = AppConfig(
            timezone="America/Los_Angeles",
            google_auth=GoogleAuthConfig(
                client_id="cid",
                client_secret="csec",
                token_path=str(token_path),
            ),
        )
        cals = list_google_calendars(cfg, http_client=http_client)
        assert len(cals) == 1
        assert cals[0].primary is True
        assert cals[0].calendar_id == "bryan@example.com"

        feed = CalendarFeedConfig(
            name="Private Google",
            type="google",
            calendar_id="bryan@example.com",
            color="#E6007E",
            highlight=True,
        )
        events = fetch_google_events(cfg, feed, 2027, 1, http_client=http_client)
        assert len(events) == 2
        assert events[0].title == "Private Dentist"
        assert events[0].all_day is False
        assert events[1].title == "Family Ski Trip"
        assert events[1].all_day is True
        assert events[1].end_date_inclusive == date(2027, 1, 21)
