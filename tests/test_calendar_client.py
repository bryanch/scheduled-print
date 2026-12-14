"""Unit tests for ICS parsing, recurrence expansion, and digest assembly."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from scheduled_print.calendar_client import build_month_digest, parse_ics_events
from scheduled_print.config import AppConfig, CalendarFeedConfig

SAMPLE_ICS = b"""BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//scheduled-print//Test//EN
BEGIN:VEVENT
UID:weekly-standup@test
DTSTART:20261202T170000Z
DTEND:20261202T173000Z
RRULE:FREQ=WEEKLY;BYDAY=WE
SUMMARY:Weekly Sync
END:VEVENT
BEGIN:VEVENT
UID:multiday-trip@test
DTSTART;VALUE=DATE:20270115
DTEND;VALUE=DATE:20270118
SUMMARY:Ski Weekend
LOCATION:Lake Tahoe
END:VEVENT
BEGIN:VEVENT
UID:cancelled-item@test
DTSTART;VALUE=DATE:20270110
DTEND;VALUE=DATE:20270111
STATUS:CANCELLED
SUMMARY:Cancelled Event
END:VEVENT
BEGIN:VEVENT
UID:dec-party@test
DTSTART:20261220T180000
DTEND:20261220T210000
SUMMARY:Holiday Dinner
END:VEVENT
END:VCALENDAR
"""


def test_parse_ics_expands_recurrences_and_skips_cancelled() -> None:
    tz = ZoneInfo("America/Los_Angeles")
    feed = CalendarFeedConfig(
        name="Personal",
        url="https://example.com/cal.ics",
        color="#0095D9",
        highlight=True,
    )

    jan_events = parse_ics_events(SAMPLE_ICS, feed, 2027, 1, tz)
    titles = [ev.title for ev in jan_events]

    assert "Cancelled Event" not in titles
    assert "Ski Weekend" in titles
    # January 2027 has 4 Wednesdays: Jan 6, 13, 20, 27
    assert titles.count("Weekly Sync") == 4

    ski = next(ev for ev in jan_events if ev.title == "Ski Weekend")
    assert ski.all_day is True
    assert ski.start_date == date(2027, 1, 15)
    assert ski.end_date_inclusive == date(2027, 1, 17)
    assert ski.is_multi_day is True


def test_build_month_digest_maps_multiday_and_recap(tmp_path: Path) -> None:
    ics_file = tmp_path / "test.ics"
    ics_file.write_bytes(SAMPLE_ICS)

    config = AppConfig(
        timezone="America/Los_Angeles",
        calendars=[
            CalendarFeedConfig(
                name="Personal",
                path=str(ics_file),
                color="#0095D9",
                highlight=True,
                include_in_recap=True,
            ),
            CalendarFeedConfig(
                name="MissingFeed",
                path=str(tmp_path / "does_not_exist.ics"),
                color="#E6007E",
            ),
        ],
    )

    digest = build_month_digest(
        config=config,
        target_year=2027,
        target_month=1,
        now=datetime(2027, 1, 1, 9, 0, tzinfo=ZoneInfo("America/Los_Angeles")),
    )

    assert digest.target_month_name == "January"
    assert digest.prev_month_name == "December"
    assert digest.prev_year == 2026

    # Multi-day Ski Weekend should appear on Jan 15, 16, and 17 in the calendar grid.
    grid_days = {
        cell.day_date: cell
        for week in digest.weeks
        for cell in week
        if cell.in_month
    }
    for day_num in (15, 16, 17):
        day_titles = [e.title for e in grid_days[date(2027, 1, day_num)].events]
        assert "Ski Weekend" in day_titles
    assert "Ski Weekend" not in [e.title for e in grid_days[date(2027, 1, 18)].events]

    # Highlights should deduplicate weekly recurring events and prioritize standout ones
    highlight_titles = [e.title for e in digest.highlights]
    assert highlight_titles.count("Weekly Sync") <= 1
    assert "Ski Weekend" in highlight_titles

    # December 2026 recap should contain Holiday Dinner + Dec Wednesdays
    recap_titles = [e.title for e in digest.recap_events]
    assert "Holiday Dinner" in recap_titles
    assert digest.recap_stats.total_events == len(digest.recap_events)
    assert digest.recap_stats.active_days > 0

    # Failed feed should produce a non-fatal warning and mark legend item as failed
    assert len(digest.warnings) == 1
    assert digest.legend[1].failed is True
