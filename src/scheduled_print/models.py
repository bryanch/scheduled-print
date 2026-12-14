"""Domain models for calendar digests, page layout, and IPP printing."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime


@dataclass(frozen=True)
class CalendarEvent:
    """A normalized single occurrence of a calendar event."""

    title: str
    start: datetime
    end: datetime
    all_day: bool
    calendar_name: str
    color: str
    highlight: bool = False
    include_in_recap: bool = True
    location: str | None = None
    description: str | None = None

    @property
    def start_date(self) -> date:
        return self.start.date()

    @property
    def end_date_inclusive(self) -> date:
        """Inclusive final date of the event (handles RFC 5545 exclusive DTEND)."""
        if self.all_day:
            # For all-day events, DTEND is exclusive (e.g., Jan 1 -> Jan 2 is 1 day).
            delta = (self.end.date() - self.start.date()).days
            if delta > 0:
                return date.fromordinal(self.end.date().toordinal() - 1)
            return self.start.date()
        # For timed events ending exactly at midnight on a subsequent day, treat previous day as final.
        if (
            self.end > self.start
            and self.end.hour == 0
            and self.end.minute == 0
            and self.end.second == 0
            and self.end.date() > self.start.date()
        ):
            return date.fromordinal(self.end.date().toordinal() - 1)
        return max(self.start.date(), self.end.date())

    @property
    def is_multi_day(self) -> bool:
        return self.end_date_inclusive > self.start_date

    @property
    def time_label(self) -> str:
        if self.all_day:
            return "All day"
        return self.start.strftime("%I:%M %p").lstrip("0")

    @property
    def short_time(self) -> str:
        if self.all_day:
            return ""
        if self.start.minute == 0:
            return self.start.strftime("%I%p").lstrip("0").lower()
        return self.start.strftime("%I:%M%p").lstrip("0").lower()


@dataclass
class DayCell:
    """Single day cell inside the monthly calendar grid."""

    day_date: date
    in_month: bool
    is_weekend: bool
    events: list[CalendarEvent] = field(default_factory=list)
    overflow_count: int = 0


@dataclass(frozen=True)
class CalendarLegendItem:
    """Legend entry for a configured calendar feed."""

    name: str
    color: str
    upcoming_count: int
    recap_count: int
    failed: bool = False


@dataclass(frozen=True)
class RecapStats:
    """Summary metrics for last month's activity."""

    total_events: int
    active_days: int
    calendars_with_events: int
    busiest_day_label: str | None = None
    busiest_day_count: int = 0


@dataclass
class MonthDigest:
    """Complete data payload passed to the single-page HTML/PDF renderer."""

    generated_at: datetime
    target_year: int
    target_month: int
    target_month_name: str
    prev_year: int
    prev_month: int
    prev_month_name: str
    weekday_headers: list[str]
    weeks: list[list[DayCell]]
    highlights: list[CalendarEvent]
    recap_events: list[CalendarEvent]
    recap_overflow_count: int
    recap_stats: RecapStats
    legend: list[CalendarLegendItem]
    warnings: list[str] = field(default_factory=list)
    printer_label: str = ""


@dataclass(frozen=True)
class MarkerSupply:
    """Ink or toner cartridge level reported by the printer over IPP."""

    name: str
    level: int | None  # 0-100, or negative/None if unknown
    color: str | None = None


@dataclass(frozen=True)
class PrinterInfo:
    """Printer attributes returned by IPP Get-Printer-Attributes."""

    uri: str
    name: str | None = None
    make_and_model: str | None = None
    state: str = "unknown"
    state_reasons: list[str] = field(default_factory=list)
    document_formats: list[str] = field(default_factory=list)
    color_supported: bool | None = None
    color_modes_supported: list[str] = field(default_factory=list)
    media_supported: list[str] = field(default_factory=list)
    markers: list[MarkerSupply] = field(default_factory=list)
    ipp_versions: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class PrintResult:
    """Result of an IPP Print-Job submission."""

    job_id: int | None
    job_uri: str | None
    job_state: str | None
    status_code: int
    status_message: str
    document_format: str
    bytes_sent: int
