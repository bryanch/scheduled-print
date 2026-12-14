"""ICS calendar feed fetching, recurrence expansion, and monthly digest assembly."""

from __future__ import annotations

import calendar
import logging
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import icalendar
import recurring_ical_events

from scheduled_print.config import AppConfig, CalendarFeedConfig, previous_month
from scheduled_print.google_auth import fetch_google_events
from scheduled_print.models import (
    CalendarEvent,
    CalendarLegendItem,
    DayCell,
    MonthDigest,
    RecapStats,
)

logger = logging.getLogger(__name__)


def _month_bounds(year: int, month: int) -> tuple[date, date, date, date]:
    """Return (first_day, last_day, query_start_date, query_end_date) for a month."""
    _, days_in_month = calendar.monthrange(year, month)
    first_day = date(year, month, 1)
    last_day = date(year, month, days_in_month)
    # Pad query by 1 day on each side using date bounds (works safely across
    # UTC, TZID-aware, floating/naive, and all-day events), then filter strictly.
    return first_day, last_day, first_day - timedelta(days=1), last_day + timedelta(days=1)


def _normalize_dt(value: date | datetime, tz: ZoneInfo) -> tuple[datetime, bool]:
    """Convert an iCalendar date/datetime to a timezone-aware datetime plus all_day flag."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=tz), False
        return value.astimezone(tz), False
    return datetime(value.year, value.month, value.day, 0, 0, 0, tzinfo=tz), True


def _clean_text(value: object | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def fetch_ics_bytes(feed: CalendarFeedConfig, client: httpx.Client | None = None) -> bytes:
    """Load raw ICS bytes from either a local path or an HTTP(S) URL."""
    if feed.path:
        path = Path(feed.path)
        return path.read_bytes()

    assert feed.url is not None
    headers = {"User-Agent": "scheduled-print/0.1 (+https://github.com/scheduled-print)"}
    if feed.bearer_token:
        headers["Authorization"] = f"Bearer {feed.bearer_token}"
    auth = httpx.BasicAuth(feed.username, feed.password or "") if feed.username else None

    owns_client = client is None
    http = client or httpx.Client(
        follow_redirects=True,
        timeout=feed.timeout_seconds,
        headers=headers,
        auth=auth,
    )
    try:
        last_exc: Exception | None = None
        for attempt in range(1, 3):
            try:
                response = http.get(
                    feed.url,
                    timeout=feed.timeout_seconds,
                    headers=headers,
                    auth=auth,
                )
                response.raise_for_status()
                return response.content
            except httpx.HTTPError as exc:
                last_exc = exc
                logger.warning(
                    "Attempt %d failed fetching calendar %r: %s",
                    attempt,
                    feed.name,
                    exc,
                )
        assert last_exc is not None
        raise last_exc
    finally:
        if owns_client:
            http.close()


def parse_ics_events(
    ics_bytes: bytes,
    feed: CalendarFeedConfig,
    year: int,
    month: int,
    tz: ZoneInfo,
) -> list[CalendarEvent]:
    """Parse an ICS payload and expand recurring events overlapping (year, month)."""
    cal = icalendar.Calendar.from_ical(ics_bytes)
    first_day, last_day, query_start, query_end = _month_bounds(year, month)
    raw_events = recurring_ical_events.of(cal).between(query_start, query_end)

    events: list[CalendarEvent] = []
    color = feed.color or "#0095D9"

    for comp in raw_events:
        status = (_clean_text(comp.get("STATUS")) or "").upper()
        if status == "CANCELLED":
            continue

        dtstart_prop = comp.get("DTSTART")
        if dtstart_prop is None:
            continue
        start_dt, all_day = _normalize_dt(dtstart_prop.dt, tz)

        dtend_prop = comp.get("DTEND")
        duration_prop = comp.get("DURATION")
        if dtend_prop is not None:
            end_dt, _ = _normalize_dt(dtend_prop.dt, tz)
        elif duration_prop is not None:
            end_dt = start_dt + duration_prop.dt
        else:
            end_dt = start_dt + timedelta(days=1) if all_day else start_dt

        if end_dt < start_dt:
            end_dt = start_dt

        title = _clean_text(comp.get("SUMMARY")) or "(Untitled event)"
        location = _clean_text(comp.get("LOCATION"))
        description = _clean_text(comp.get("DESCRIPTION"))

        event = CalendarEvent(
            title=title,
            start=start_dt,
            end=end_dt,
            all_day=all_day,
            calendar_name=feed.name,
            color=color,
            highlight=feed.highlight,
            include_in_recap=feed.include_in_recap,
            location=location,
            description=description,
        )

        # Strictly filter to events overlapping the requested month.
        if event.end_date_inclusive < first_day or event.start_date > last_day:
            continue

        events.append(event)

    return events


def _event_sort_key(event: CalendarEvent) -> tuple[date, int, datetime, str]:
    return (
        event.start_date,
        0 if event.all_day else 1,
        event.start,
        event.title.lower(),
    )


def _cell_event_sort_key(event: CalendarEvent) -> tuple[int, int, datetime, str]:
    return (
        0 if event.highlight else 1,
        0 if event.all_day else 1,
        event.start,
        event.title.lower(),
    )


def _select_highlights(
    upcoming_events: list[CalendarEvent],
    max_highlights: int,
) -> list[CalendarEvent]:
    """Select the most notable, distinct upcoming events for the Highlights strip.

    Deduplicates repeated occurrences of the same event title within the month and
    deprioritizes frequent routine events (e.g. weekly trash pickup) so standout
    events take precedence.
    """
    if max_highlights <= 0 or not upcoming_events:
        return []

    title_counts: Counter[tuple[str, str]] = Counter(
        (ev.title.lower(), ev.calendar_name) for ev in upcoming_events
    )

    seen_titles: set[tuple[str, str]] = set()
    unique: list[CalendarEvent] = []
    for event in sorted(upcoming_events, key=_event_sort_key):
        key = (event.title.lower(), event.calendar_name)
        if key not in seen_titles:
            seen_titles.add(key)
            unique.append(event)

    def _priority(ev: CalendarEvent) -> tuple[int, int, int, int, date, datetime]:
        freq = title_counts[(ev.title.lower(), ev.calendar_name)]
        is_routine = 1 if freq >= 3 else 0
        return (
            is_routine,
            0 if ev.highlight else 1,
            0 if ev.is_multi_day else 1,
            0 if ev.all_day else 1,
            ev.start_date,
            ev.start,
        )

    picked = sorted(unique, key=_priority)[:max_highlights]
    return sorted(picked, key=_event_sort_key)


def _build_calendar_grid(
    year: int,
    month: int,
    week_start: str,
    upcoming_events: list[CalendarEvent],
    max_events_per_day: int,
) -> tuple[list[str], list[list[DayCell]]]:
    """Build week rows of DayCell objects with events mapped onto each day."""
    first_weekday = calendar.SUNDAY if week_start == "sunday" else calendar.MONDAY
    cal = calendar.Calendar(firstweekday=first_weekday)
    headers = (
        ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
        if week_start == "sunday"
        else ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    )

    _, days_in_month = calendar.monthrange(year, month)
    first_day = date(year, month, 1)
    last_day = date(year, month, days_in_month)

    events_by_day: dict[date, list[CalendarEvent]] = {}
    for event in upcoming_events:
        span_start = max(first_day, event.start_date)
        span_end = min(last_day, event.end_date_inclusive)
        cursor = span_start
        while cursor <= span_end:
            events_by_day.setdefault(cursor, []).append(event)
            cursor += timedelta(days=1)

    weeks: list[list[DayCell]] = []
    for week_dates in cal.monthdatescalendar(year, month):
        row: list[DayCell] = []
        for day_date in week_dates:
            in_month = day_date.month == month
            day_events = sorted(
                events_by_day.get(day_date, []) if in_month else [],
                key=_cell_event_sort_key,
            )
            visible = day_events[:max_events_per_day]
            overflow = max(0, len(day_events) - max_events_per_day)
            row.append(
                DayCell(
                    day_date=day_date,
                    in_month=in_month,
                    is_weekend=day_date.weekday() in (5, 6),
                    events=visible,
                    overflow_count=overflow,
                )
            )
        weeks.append(row)

    return headers, weeks


def _compute_recap_stats(
    recap_events: list[CalendarEvent],
    prev_year: int,
    prev_month: int,
) -> RecapStats:
    """Compute compact summary stats for the previous month."""
    if not recap_events:
        return RecapStats(total_events=0, active_days=0, calendars_with_events=0)

    _, days_in_prev = calendar.monthrange(prev_year, prev_month)
    first_day = date(prev_year, prev_month, 1)
    last_day = date(prev_year, prev_month, days_in_prev)

    day_counts: Counter[date] = Counter()
    calendars_seen: set[str] = set()

    for event in recap_events:
        calendars_seen.add(event.calendar_name)
        clamped_start = max(first_day, event.start_date)
        day_counts[clamped_start] += 1

    busiest_day, busiest_count = day_counts.most_common(1)[0]
    busiest_label = f"{busiest_day.strftime('%b')} {busiest_day.day}"

    return RecapStats(
        total_events=len(recap_events),
        active_days=len(day_counts),
        calendars_with_events=len(calendars_seen),
        busiest_day_label=busiest_label,
        busiest_day_count=busiest_count,
    )


def build_month_digest(
    config: AppConfig,
    target_year: int,
    target_month: int,
    now: datetime | None = None,
    http_client: httpx.Client | None = None,
    printer_label: str = "",
) -> MonthDigest:
    """Fetch all configured ICS feeds and assemble the complete MonthDigest."""
    tz = config.tzinfo
    generated_at = now.astimezone(tz) if now else datetime.now(tz)
    prev_year, prev_month = previous_month(target_year, target_month)

    upcoming_all: list[CalendarEvent] = []
    recap_all: list[CalendarEvent] = []
    legend: list[CalendarLegendItem] = []
    warnings: list[str] = []

    for feed in config.calendars:
        color = feed.color or "#0095D9"
        try:
            if feed.type == "google":
                upcoming = fetch_google_events(
                    config, feed, target_year, target_month, http_client=http_client
                )
                recap = (
                    fetch_google_events(
                        config, feed, prev_year, prev_month, http_client=http_client
                    )
                    if feed.include_in_recap
                    else []
                )
            else:
                raw_ics = fetch_ics_bytes(feed, client=http_client)
                upcoming = parse_ics_events(raw_ics, feed, target_year, target_month, tz)
                recap = (
                    parse_ics_events(raw_ics, feed, prev_year, prev_month, tz)
                    if feed.include_in_recap
                    else []
                )
            upcoming_all.extend(upcoming)
            recap_all.extend(recap)
            legend.append(
                CalendarLegendItem(
                    name=feed.name,
                    color=color,
                    upcoming_count=len(upcoming),
                    recap_count=len(recap),
                    failed=False,
                )
            )
            logger.info(
                "Loaded calendar %r: %d upcoming, %d recap events",
                feed.name,
                len(upcoming),
                len(recap),
            )
        except Exception as exc:
            msg = f"Calendar '{feed.name}' unavailable: {exc}"
            logger.error(msg)
            warnings.append(msg)
            legend.append(
                CalendarLegendItem(
                    name=feed.name,
                    color=color,
                    upcoming_count=0,
                    recap_count=0,
                    failed=True,
                )
            )

    # Deduplicate recap events and sort chronologically.
    recap_sorted = sorted(recap_all, key=_event_sort_key)
    dedup_recap: list[CalendarEvent] = []
    seen_recap: set[tuple[date, str, str]] = set()
    for ev in recap_sorted:
        key = (ev.start_date, ev.title.lower(), ev.calendar_name)
        if key not in seen_recap:
            seen_recap.add(key)
            dedup_recap.append(ev)

    recap_stats = _compute_recap_stats(dedup_recap, prev_year, prev_month)
    max_recap = config.page.max_recap_events
    visible_recap = dedup_recap[:max_recap]
    recap_overflow = max(0, len(dedup_recap) - max_recap)

    weekday_headers, weeks = _build_calendar_grid(
        year=target_year,
        month=target_month,
        week_start=config.page.week_start,
        upcoming_events=upcoming_all,
        max_events_per_day=config.page.max_events_per_day,
    )
    highlights = _select_highlights(upcoming_all, config.page.max_highlights)

    return MonthDigest(
        generated_at=generated_at,
        target_year=target_year,
        target_month=target_month,
        target_month_name=calendar.month_name[target_month],
        prev_year=prev_year,
        prev_month=prev_month,
        prev_month_name=calendar.month_name[prev_month],
        weekday_headers=weekday_headers,
        weeks=weeks,
        highlights=highlights,
        recap_events=visible_recap,
        recap_overflow_count=recap_overflow,
        recap_stats=recap_stats,
        legend=legend,
        warnings=warnings,
        printer_label=printer_label or config.printer.name or config.printer.uri,
    )
