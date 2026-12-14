"""Configuration loading, validation, secret masking, and persistence."""

from __future__ import annotations

import os
import re
from datetime import date
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from croniter import croniter
from pydantic import BaseModel, Field, field_validator, model_validator

# Vibrant CMY + secondary accent palette so multiple feeds exercise every cartridge.
DEFAULT_PALETTE = [
    "#0095D9",  # Cyan-Blue
    "#E6007E",  # Magenta
    "#D99B00",  # Yellow-Amber
    "#009E60",  # Emerald Green
    "#7B2CBF",  # Violet
    "#E85D04",  # Warm Orange
]

_ENV_VAR_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-(.*?))?\}")
_HEX_COLOR_PATTERN = re.compile(r"^#[0-9A-Fa-f]{6}$")


def expand_env_vars(value: Any) -> Any:
    """Recursively expand ${VAR} and ${VAR:-default} placeholders in loaded YAML."""
    if isinstance(value, str):
        def _replace(match: re.Match[str]) -> str:
            var_name = match.group(1)
            default_val = match.group(2)
            env_val = os.environ.get(var_name)
            if env_val is not None:
                return env_val
            if default_val is not None:
                return default_val
            return match.group(0)

        return _ENV_VAR_PATTERN.sub(_replace, value)
    if isinstance(value, list):
        return [expand_env_vars(item) for item in value]
    if isinstance(value, dict):
        return {k: expand_env_vars(v) for k, v in value.items()}
    return value


class ScheduleConfig(BaseModel):
    cron: str = "0 9 1 * *"
    target_month: Literal["auto", "current", "next"] = "auto"
    run_on_startup: bool = False
    retry_attempts: int = Field(default=3, ge=1, le=20)
    retry_delay_minutes: int = Field(default=15, ge=1, le=240)

    @field_validator("cron")
    @classmethod
    def validate_cron(cls, value: str) -> str:
        cleaned = value.strip()
        if not croniter.is_valid(cleaned):
            raise ValueError(f"Invalid cron expression: {value!r}")
        return cleaned


class PrinterConfig(BaseModel):
    uri: str = ""
    name: str = ""
    document_format: Literal[
        "auto", "application/pdf", "image/pwg-raster", "image/jpeg"
    ] = "auto"
    color_mode: Literal["color", "auto", "monochrome"] = "color"
    verify_tls: bool = False
    timeout_seconds: float = Field(default=30.0, gt=0, le=300)
    username: str | None = None
    password: str | None = None

    @field_validator("uri")
    @classmethod
    def validate_uri(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            return ""
        if not cleaned.startswith(("ipp://", "ipps://", "http://", "https://")):
            raise ValueError(
                "Printer URI must start with ipp://, ipps://, http://, or https://"
            )
        return cleaned

    @property
    def is_configured(self) -> bool:
        return bool(self.uri.strip())


class PageConfig(BaseModel):
    paper_size: Literal["letter", "a4"] = "letter"
    week_start: Literal["sunday", "monday"] = "sunday"
    title: str = "Monthly Digest"
    include_cmyk_bar: bool = True
    max_events_per_day: int = Field(default=3, ge=1, le=6)
    max_highlights: int = Field(default=6, ge=0, le=12)
    max_recap_events: int = Field(default=18, ge=0, le=40)
    archive_dir: str | None = "/data/output"


class WebConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = Field(default=8080, ge=1, le=65535)
    db_path: str | None = None


class GoogleAuthConfig(BaseModel):
    """OAuth 2.0 client credentials for private Google Calendar API access."""

    client_id: str = ""
    client_secret: str = ""
    redirect_uri: str = ""
    token_path: str | None = None

    @property
    def is_configured(self) -> bool:
        return bool(self.client_id.strip() and self.client_secret.strip())


class CalendarFeedConfig(BaseModel):
    name: str
    type: Literal["ics", "google"] = "ics"
    url: str | None = None
    path: str | None = None
    calendar_id: str | None = None
    username: str | None = None
    password: str | None = None
    bearer_token: str | None = None
    color: str | None = None
    highlight: bool = False
    include_in_recap: bool = True
    timeout_seconds: float = Field(default=20.0, gt=0, le=120)

    @field_validator("url")
    @classmethod
    def normalize_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        # Apple iCloud and many calendar providers share webcal:// or webcals:// links.
        if cleaned.lower().startswith("webcal://"):
            return "https://" + cleaned[len("webcal://") :]
        if cleaned.lower().startswith("webcals://"):
            return "https://" + cleaned[len("webcals://") :]
        return cleaned

    @field_validator("path", "calendar_id", "username", "password", "bearer_token")
    @classmethod
    def strip_optional_str(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator("color")
    @classmethod
    def validate_color(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        cleaned = value.strip()
        if not _HEX_COLOR_PATTERN.match(cleaned):
            raise ValueError(
                f"Calendar color must be a 6-digit hex code like #0095D9, got {value!r}"
            )
        return cleaned.upper()

    @model_validator(mode="after")
    def validate_source(self) -> CalendarFeedConfig:
        if self.type == "google":
            if not self.calendar_id:
                raise ValueError(
                    f"Google calendar {self.name!r} must specify 'calendar_id' (e.g. 'primary')."
                )
        else:
            if not self.url and not self.path:
                raise ValueError(
                    f"ICS calendar {self.name!r} must specify either 'url' or 'path'."
                )
        return self


class AppConfig(BaseModel):
    timezone: str = "America/Los_Angeles"
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)
    printer: PrinterConfig = Field(default_factory=PrinterConfig)
    page: PageConfig = Field(default_factory=PageConfig)
    web: WebConfig = Field(default_factory=WebConfig)
    google_auth: GoogleAuthConfig = Field(default_factory=GoogleAuthConfig)
    calendars: list[CalendarFeedConfig] = Field(default_factory=list)

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Unknown IANA timezone: {value!r}") from exc
        return value

    @model_validator(mode="after")
    def assign_default_colors(self) -> AppConfig:
        for idx, feed in enumerate(self.calendars):
            if feed.color is None:
                feed.color = DEFAULT_PALETTE[idx % len(DEFAULT_PALETTE)]
        return self

    @property
    def tzinfo(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


def resolve_target_month(
    reference_date: date,
    mode: Literal["auto", "current", "next"] = "auto",
    override: str | None = None,
) -> tuple[int, int]:
    """Return (year, month) for the upcoming/featured calendar month."""
    if override:
        match = re.fullmatch(r"(\d{4})-(\d{1,2})", override.strip())
        if not match:
            raise ValueError(
                f"Invalid month format {override!r}; expected YYYY-MM (e.g. 2027-01)."
            )
        year, month = int(match.group(1)), int(match.group(2))
        if not 1 <= month <= 12:
            raise ValueError(f"Month must be 1..12, got {month}.")
        return year, month

    use_next = mode == "next" or (mode == "auto" and reference_date.day >= 16)
    if use_next:
        if reference_date.month == 12:
            return reference_date.year + 1, 1
        return reference_date.year, reference_date.month + 1
    return reference_date.year, reference_date.month


def previous_month(year: int, month: int) -> tuple[int, int]:
    """Return (year, month) immediately preceding (year, month)."""
    if month == 1:
        return year - 1, 12
    return year, month - 1


def load_config(config_path: str | Path | None = None) -> AppConfig:
    """Load configuration from YAML, applying optional env-var overrides."""
    resolved = Path(
        config_path or os.environ.get("SCHEDULED_PRINT_CONFIG", "config.yaml")
    )
    if not resolved.exists():
        raise FileNotFoundError(
            f"Config file not found at {resolved}. "
            "Copy config.example.yaml to config.yaml or start the Web UI to configure."
        )

    raw_text = resolved.read_text(encoding="utf-8")
    raw_data = yaml.safe_load(raw_text) or {}
    expanded = expand_env_vars(raw_data)

    # Allow convenient container-level overrides for common settings.
    if os.environ.get("TZ") and "timezone" not in raw_data:
        expanded["timezone"] = os.environ["TZ"]
    if os.environ.get("PRINTER_URI"):
        expanded.setdefault("printer", {})["uri"] = os.environ["PRINTER_URI"]
    if os.environ.get("CRON_SCHEDULE"):
        expanded.setdefault("schedule", {})["cron"] = os.environ["CRON_SCHEDULE"]
    if os.environ.get("WEB_HOST"):
        expanded.setdefault("web", {})["host"] = os.environ["WEB_HOST"]
    if os.environ.get("WEB_PORT"):
        expanded.setdefault("web", {})["port"] = int(os.environ["WEB_PORT"])
    if os.environ.get("GOOGLE_CLIENT_ID"):
        expanded.setdefault("google_auth", {})["client_id"] = os.environ["GOOGLE_CLIENT_ID"]
    if os.environ.get("GOOGLE_CLIENT_SECRET"):
        expanded.setdefault("google_auth", {})["client_secret"] = os.environ["GOOGLE_CLIENT_SECRET"]

    return AppConfig.model_validate(expanded)


def mask_url_secret(url: str | None) -> str | None:
    """Redact private tokens/paths from ICS URLs for safe read-only display."""
    if not url:
        return url

    parts = urlsplit(url)
    path_segments = [seg for seg in parts.path.split("/") if seg]
    if len(path_segments) <= 1:
        masked_path = parts.path
    else:
        masked_segments: list[str] = []
        for idx, seg in enumerate(path_segments):
            # Keep the first segment and filename (e.g. basic.ics), redact middle tokens
            if idx == 0 or (idx == len(path_segments) - 1 and seg.endswith(".ics")):
                masked_segments.append(seg)
            elif len(seg) > 8:
                masked_segments.append(f"{seg[:4]}••••{seg[-2:]}")
            else:
                masked_segments.append("••••")
        masked_path = "/" + "/".join(masked_segments)
    query_part = "?••••" if parts.query else ""
    return f"{parts.scheme}://{parts.netloc}{masked_path}{query_part}"


def save_config(config: AppConfig, config_path: str | Path) -> Path:
    """Persist validated AppConfig back to YAML."""
    resolved = Path(config_path)
    resolved.parent.mkdir(parents=True, exist_ok=True)
    payload = config.model_dump(mode="json", exclude_none=True)
    yaml_text = yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)
    resolved.write_text(yaml_text, encoding="utf-8")
    return resolved
