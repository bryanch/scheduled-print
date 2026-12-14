"""Monthly print pipeline execution and cron daemon loop."""

from __future__ import annotations

import logging
import signal
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from croniter import croniter

from scheduled_print.calendar_client import build_month_digest
from scheduled_print.config import AppConfig, resolve_target_month
from scheduled_print.ipp_client import IPPClient, negotiate_document_format
from scheduled_print.models import MonthDigest, PrintResult
from scheduled_print.renderer import (
    convert_pdf_to_jpeg,
    convert_pdf_to_pwg_raster,
    render_html,
    render_pdf,
)

logger = logging.getLogger(__name__)


@dataclass
class RunOutcome:
    """Summary of a single monthly digest generation & optional print."""

    digest: MonthDigest
    html: str
    pdf_bytes: bytes
    archived_path: Path | None
    print_result: PrintResult | None


def _archive_pdf(
    pdf_bytes: bytes,
    archive_dir: str | Path | None,
    year: int,
    month: int,
) -> Path | None:
    if not archive_dir:
        return None
    out_dir = Path(archive_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{year:04d}-{month:02d}-digest.pdf"
    out_path.write_bytes(pdf_bytes)
    logger.info("Saved PDF archive to %s (%d bytes)", out_path, len(pdf_bytes))
    return out_path


def _prepare_print_payload(
    pdf_bytes: bytes,
    document_format: str,
    paper_size: str,
) -> bytes:
    if document_format == "application/pdf":
        return pdf_bytes
    if document_format == "image/pwg-raster":
        logger.info("Converting PDF to 300 DPI sRGB PWG Raster for printer...")
        return convert_pdf_to_pwg_raster(pdf_bytes, paper_size=paper_size)  # type: ignore[arg-type]
    if document_format == "image/jpeg":
        logger.info("Converting PDF to 300 DPI JPEG for printer...")
        return convert_pdf_to_jpeg(pdf_bytes)
    raise ValueError(f"Unsupported print document format: {document_format!r}")


def execute_monthly_print(
    config: AppConfig,
    month_override: str | None = None,
    dry_run: bool = False,
    archive_dir_override: str | Path | None = None,
    now: datetime | None = None,
) -> RunOutcome:
    """Fetch calendars, render the monthly page, archive PDF, and send to printer."""
    tz = config.tzinfo
    current_time = now.astimezone(tz) if now else datetime.now(tz)
    target_year, target_month = resolve_target_month(
        reference_date=current_time.date(),
        mode=config.schedule.target_month,
        override=month_override,
    )
    logger.info(
        "Generating monthly digest for %04d-%02d (dry_run=%s)",
        target_year,
        target_month,
        dry_run,
    )

    ipp_client = IPPClient(config.printer)
    printer_label = config.printer.name or ""
    chosen_format = (
        config.printer.document_format
        if config.printer.document_format != "auto"
        else "application/pdf"
    )

    if not dry_run:
        try:
            info = ipp_client.get_printer_attributes()
            if not printer_label:
                printer_label = info.name or info.make_and_model or config.printer.uri
            chosen_format = negotiate_document_format(
                config.printer.document_format,
                info.document_formats,
            )
            logger.info(
                "Printer %r state=%s, negotiated format=%s",
                printer_label,
                info.state,
                chosen_format,
            )
        except Exception as exc:
            logger.warning(
                "Could not query printer capabilities before printing (%s); "
                "proceeding with format=%s",
                exc,
                chosen_format,
            )

    digest = build_month_digest(
        config=config,
        target_year=target_year,
        target_month=target_month,
        now=current_time,
        printer_label=printer_label or config.printer.uri,
    )
    html = render_html(digest, config.page)
    pdf_bytes = render_pdf(html)

    archive_target = (
        archive_dir_override
        if archive_dir_override is not None
        else config.page.archive_dir
    )
    archived_path = _archive_pdf(pdf_bytes, archive_target, target_year, target_month)

    if dry_run:
        logger.info("Dry-run enabled; skipping IPP transmission.")
        return RunOutcome(
            digest=digest,
            html=html,
            pdf_bytes=pdf_bytes,
            archived_path=archived_path,
            print_result=None,
        )

    payload = _prepare_print_payload(pdf_bytes, chosen_format, config.page.paper_size)
    job_name = f"{config.page.title} - {digest.target_month_name} {digest.target_year}"
    result = ipp_client.print_job(
        document_bytes=payload,
        document_format=chosen_format,
        job_name=job_name,
        paper_size=config.page.paper_size,
        color_mode=config.printer.color_mode,
    )
    logger.info(
        "Print job submitted! job_id=%s state=%s format=%s bytes=%d status=%s",
        result.job_id,
        result.job_state,
        result.document_format,
        result.bytes_sent,
        result.status_message,
    )
    return RunOutcome(
        digest=digest,
        html=html,
        pdf_bytes=pdf_bytes,
        archived_path=archived_path,
        print_result=result,
    )


def execute_with_retries(
    config: AppConfig,
    stop_event: threading.Event | None = None,
) -> RunOutcome | None:
    """Run execute_monthly_print with configured retry attempts for sleeping printers."""
    attempts = config.schedule.retry_attempts
    delay_seconds = config.schedule.retry_delay_minutes * 60

    for attempt in range(1, attempts + 1):
        try:
            return execute_monthly_print(config)
        except Exception as exc:
            logger.error(
                "Print job attempt %d/%d failed: %s",
                attempt,
                attempts,
                exc,
                exc_info=True,
            )
            if attempt >= attempts:
                logger.error("All %d print attempts exhausted for this cycle.", attempts)
                return None
            logger.info(
                "Retrying in %d minute(s)...",
                config.schedule.retry_delay_minutes,
            )
            if stop_event is not None:
                if stop_event.wait(timeout=delay_seconds):
                    logger.info("Shutdown requested during retry backoff; stopping.")
                    return None
            else:
                threading.Event().wait(timeout=delay_seconds)
    return None


def run_daemon(config: AppConfig) -> None:
    """Run the monthly cron loop until SIGINT or SIGTERM is received."""
    stop_event = threading.Event()

    def _handle_signal(signum: int, _frame: object) -> None:
        sig_name = signal.Signals(signum).name
        logger.info("Received %s; shutting down scheduler gracefully.", sig_name)
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    logger.info(
        "Starting scheduled-print daemon (cron=%r, timezone=%s, printer=%s)",
        config.schedule.cron,
        config.timezone,
        config.printer.uri,
    )

    if config.schedule.run_on_startup:
        logger.info("run_on_startup=true; executing initial print now.")
        execute_with_retries(config, stop_event=stop_event)

    tz = config.tzinfo
    while not stop_event.is_set():
        now = datetime.now(tz)
        next_run: datetime = croniter(config.schedule.cron, now).get_next(datetime)
        wait_seconds = max(1.0, (next_run - now).total_seconds())
        logger.info(
            "Next scheduled print: %s (in %.1f hours)",
            next_run.strftime("%Y-%m-%d %H:%M:%S %Z"),
            wait_seconds / 3600.0,
        )

        # Wait in bounded intervals so clock/DST adjustments stay accurate.
        while not stop_event.is_set():
            remaining = (next_run - datetime.now(tz)).total_seconds()
            if remaining <= 0:
                break
            stop_event.wait(timeout=min(remaining, 300.0))

        if stop_event.is_set():
            break

        execute_with_retries(config, stop_event=stop_event)

    logger.info("scheduled-print daemon stopped.")
