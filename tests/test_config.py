"""Unit tests for configuration loading, validation, and month resolution."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from scheduled_print.config import (
    AppConfig,
    CalendarFeedConfig,
    expand_env_vars,
    load_config,
    previous_month,
    resolve_target_month,
)


def test_expand_env_vars_supports_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MY_SECRET_URL", "https://example.com/cal.ics")
    data = {
        "url": "${MY_SECRET_URL}",
        "fallback": "${UNSET_VAR:-http://fallback.local}",
        "missing": "${STILL_UNSET}",
    }
    expanded = expand_env_vars(data)
    assert expanded["url"] == "https://example.com/cal.ics"
    assert expanded["fallback"] == "http://fallback.local"
    assert expanded["missing"] == "${STILL_UNSET}"


def test_webcal_url_is_normalized_to_https() -> None:
    feed = CalendarFeedConfig(name="iCloud", url="webcal://p12-caldav.icloud.com/published/2/abc")
    assert feed.url == "https://p12-caldav.icloud.com/published/2/abc"


def test_default_palette_assigned_to_feeds() -> None:
    cfg = AppConfig(
        calendars=[
            CalendarFeedConfig(name="One", url="https://example.com/1.ics"),
            CalendarFeedConfig(name="Two", url="https://example.com/2.ics"),
        ]
    )
    assert cfg.calendars[0].color == "#0095D9"
    assert cfg.calendars[1].color == "#E6007E"


def test_invalid_cron_raises() -> None:
    with pytest.raises(ValueError, match="Invalid cron"):
        AppConfig(schedule={"cron": "not a cron"})


def test_invalid_timezone_raises() -> None:
    with pytest.raises(ValueError, match="Unknown IANA timezone"):
        AppConfig(timezone="Mars/Olympus_Mons")


def test_resolve_target_month_modes() -> None:
    # Auto mode: early month prints current month; late month prints next month
    assert resolve_target_month(date(2027, 1, 1), mode="auto") == (2027, 1)
    assert resolve_target_month(date(2026, 12, 28), mode="auto") == (2027, 1)

    # Explicit modes
    assert resolve_target_month(date(2026, 12, 28), mode="current") == (2026, 12)
    assert resolve_target_month(date(2026, 12, 1), mode="next") == (2027, 1)

    # Override always wins
    assert resolve_target_month(date(2026, 12, 1), mode="auto", override="2027-05") == (2027, 5)


def test_previous_month_year_rollover() -> None:
    assert previous_month(2027, 1) == (2026, 12)
    assert previous_month(2027, 6) == (2027, 5)


def test_load_config_from_yaml_and_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        """
timezone: "America/New_York"
schedule:
  cron: "30 8 1 * *"
printer:
  uri: "ipp://192.168.1.99:631/ipp/print"
calendars:
  - name: "Personal"
    url: "${TEST_ICS_URL}"
    highlight: true
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("TEST_ICS_URL", "webcal://example.org/personal.ics")

    cfg = load_config(cfg_file)
    assert cfg.timezone == "America/New_York"
    assert cfg.schedule.cron == "30 8 1 * *"
    assert cfg.printer.uri == "ipp://192.168.1.99:631/ipp/print"
    assert cfg.calendars[0].url == "https://example.org/personal.ics"
    assert cfg.calendars[0].highlight is True
