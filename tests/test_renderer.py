"""Unit tests for HTML template rendering and CMYK maintenance layout."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from scheduled_print.calendar_client import build_month_digest
from scheduled_print.config import AppConfig, CalendarFeedConfig, PageConfig
from scheduled_print.renderer import render_html, tint_hex


def test_tint_hex_blends_toward_white() -> None:
    assert tint_hex("#000000", 0.0) == "#FFFFFF"
    assert tint_hex("#000000", 1.0) == "#000000"
    assert tint_hex("#00AEEF", 0.15) == "#D9F3FD"


def test_render_html_contains_all_sections_and_cmyk_bar() -> None:
    sample_ics = Path(__file__).resolve().parents[1] / "examples" / "sample.ics"
    config = AppConfig(
        timezone="America/Los_Angeles",
        page=PageConfig(paper_size="letter", include_cmyk_bar=True),
        calendars=[
            CalendarFeedConfig(
                name="Family",
                path=str(sample_ics),
                color="#0095D9",
                highlight=True,
            )
        ],
    )
    digest = build_month_digest(
        config=config,
        target_year=2027,
        target_month=1,
        now=datetime(2027, 1, 1, 9, 0, tzinfo=ZoneInfo("America/Los_Angeles")),
        printer_label="HP OfficeJet",
    )

    html = render_html(digest, config.page)

    assert "size: letter portrait;" in html
    assert "January" in html
    assert "2027" in html
    assert "December 2026 in Review" in html
    assert "January Highlights" in html
    assert "Nozzle Care" in html
    assert "#00AEEF" in html  # Cyan swatch
    assert "#EC008C" in html  # Magenta swatch
    assert "#FFF200" in html  # Yellow swatch
    assert "HP OfficeJet" in html
    assert "Monthly Budget Check-In" in html


def test_render_html_handles_empty_calendars_and_optional_cmyk_bar() -> None:
    config = AppConfig(
        page=PageConfig(paper_size="a4", include_cmyk_bar=False),
        calendars=[],
    )
    digest = build_month_digest(
        config=config,
        target_year=2027,
        target_month=2,
        now=datetime(2027, 2, 1, 9, 0, tzinfo=ZoneInfo("America/Los_Angeles")),
    )

    html = render_html(digest, config.page)

    assert "size: A4 portrait;" in html
    assert "No upcoming events scheduled yet" in html
    assert "No recorded events from January 2027" in html
    assert "Nozzle Care" not in html
