"""Monthly print pipeline execution, job history recording, and cron daemon loop."""

from __future__ import annotations

import calendar
import logging
import signal
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from croniter import croniter

from scheduled_print.calendar_client import build_month_digest
from scheduled_print.config import AppConfig, resolve_target_month
from scheduled_print.history import JobHistoryStore, resolve_db_path
from scheduled_print.ipp_client import IPPClient, negotiate_document_format
from scheduled_print.models import MonthDigest, PrintResult
from scheduled_print.renderer import (
    convert_pdf_to_jpeg,
    convert_pdf_to_pwg_raster,
    render_html,
    render_pdf,
)

logger = logging.getLogger(__name__)


class JobAlreadyRunningError(RuntimeError):
    """Raised when a manual print is triggered while another job is active."""


@dataclass
class RunOutcome:
    """Summary of a single monthly digest generation & optional print."""

    digest: MonthDigest
    html: str
    pdf_bytes: bytes
    archived_path: Path | None
    html_path: Path | None
    print_result: PrintResult | None
    history_job_id: int | None = None


def _save_archive_files(
    *,
    html: str,
    pdf_bytes: bytes,
    archive_dir: str | Path | None,
    year: int,
    month: int,
    job_id: int | None = None,
) -> tuple[Path | None, Path | None]:
    """Save HTML and PDF artifacts to the archive directory."""
    if not archive_dir:
        return None, None
    out_dir = Path(archive_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    stem = f"{year:04d}-{month:02d}-job-{job_id}" if job_id is not None else f"{year:04d}-{month:02d}-digest"
    html_path = out_dir / f"{stem}.html"
    html_path.write_text(html, encoding="utf-8")

    pdf_path: Path | None = None
    if pdf_bytes:
        pdf_path = out_dir / f"{stem}.pdf"
        pdf_path.write_bytes(pdf_bytes)
        # Also keep a convenient latest-for-month copy.
        latest_pdf = out_dir / f"{year:04d}-{month:02d}-digest.pdf"
        if latest_pdf != pdf_path:
            latest_pdf.write_bytes(pdf_bytes)
        logger.info("Saved PDF archive to %s (%d bytes)", pdf_path, len(pdf_bytes))

    return pdf_path, html_path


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
    trigger: str = "cli",
    history: JobHistoryStore | None = None,
    existing_job_id: int | None = None,
) -> RunOutcome:
    """Fetch calendars, render the monthly page, archive artifacts, record history, and print."""
    tz = config.tzinfo
    current_time = now.astimezone(tz) if now else datetime.now(tz)
    target_year, target_month = resolve_target_month(
        reference_date=current_time.date(),
        mode=config.schedule.target_month,
        override=month_override,
    )
    target_month_code = f"{target_year:04d}-{target_month:02d}"
    target_month_label = f"{calendar.month_name[target_month]} {target_year}"

    logger.info(
        "Generating monthly digest for %s (dry_run=%s, trigger=%s)",
        target_month_code,
        dry_run,
        trigger,
    )

    job_id = existing_job_id
    if history is not None and job_id is None:
        job_id = history.create_job(
            started_at=current_time,
            trigger=trigger,
            target_month=target_month_code,
            target_month_label=target_month_label,
            printer_uri=config.printer.uri,
            printer_name=config.printer.name,
        )

    printer_label = config.printer.name or ""
    chosen_format = (
        config.printer.document_format
        if config.printer.document_format != "auto"
        else "application/pdf"
    )
    digest: MonthDigest | None = None
    pdf_path: Path | None = None
    html_path: Path | None = None
    extra_warnings: list[str] = []

    try:
        ipp_client: IPPClient | None = None
        if not dry_run:
            if not config.printer.is_configured:
                raise ValueError(
                    "No printer configured yet. Open Configuration to set your printer IPP URI."
                )
            ipp_client = IPPClient(config.printer)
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

        pdf_bytes = b""
        try:
            pdf_bytes = render_pdf(html)
        except OSError as exc:
            if dry_run:
                msg = f"PDF skipped in dry-run (WeasyPrint native libraries unavailable): {exc}"
                logger.warning(msg)
                extra_warnings.append(msg)
            else:
                raise

        archive_target = (
            archive_dir_override
            if archive_dir_override is not None
            else config.page.archive_dir
        )
        pdf_path, html_path = _save_archive_files(
            html=html,
            pdf_bytes=pdf_bytes,
            archive_dir=archive_target,
            year=target_year,
            month=target_month,
            job_id=job_id,
        )

        upcoming_count = sum(item.upcoming_count for item in digest.legend)
        recap_count = digest.recap_stats.total_events
        all_warnings = list(digest.warnings) + extra_warnings

        if dry_run:
            logger.info("Dry-run enabled; skipping IPP transmission.")
            if history is not None and job_id is not None:
                history.complete_job(
                    job_id,
                    finished_at=datetime.now(tz),
                    status="dry_run",
                    printer_name=printer_label,
                    document_format="application/pdf" if pdf_bytes else "text/html",
                    bytes_sent=len(pdf_bytes) if pdf_bytes else len(html.encode("utf-8")),
                    events_upcoming=upcoming_count,
                    events_recap=recap_count,
                    pdf_path=str(pdf_path) if pdf_path else None,
                    html_path=str(html_path) if html_path else None,
                    warnings=all_warnings,
                )
            return RunOutcome(
                digest=digest,
                html=html,
                pdf_bytes=pdf_bytes,
                archived_path=pdf_path,
                html_path=html_path,
                print_result=None,
                history_job_id=job_id,
            )

        payload = _prepare_print_payload(pdf_bytes, chosen_format, config.page.paper_size)
        job_name = f"{config.page.title} - {digest.target_month_name} {digest.target_year}"
        assert ipp_client is not None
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

        if history is not None and job_id is not None:
            history.complete_job(
                job_id,
                finished_at=datetime.now(tz),
                status="success",
                printer_name=printer_label,
                document_format=result.document_format,
                bytes_sent=result.bytes_sent,
                ipp_job_id=result.job_id,
                events_upcoming=upcoming_count,
                events_recap=recap_count,
                pdf_path=str(pdf_path) if pdf_path else None,
                html_path=str(html_path) if html_path else None,
                warnings=all_warnings,
            )

        return RunOutcome(
            digest=digest,
            html=html,
            pdf_bytes=pdf_bytes,
            archived_path=pdf_path,
            html_path=html_path,
            print_result=result,
            history_job_id=job_id,
        )

    except Exception as exc:
        if history is not None and job_id is not None:
            history.complete_job(
                job_id,
                finished_at=datetime.now(tz),
                status="failed",
                printer_name=printer_label,
                document_format=chosen_format,
                events_upcoming=sum(i.upcoming_count for i in digest.legend) if digest else 0,
                events_recap=digest.recap_stats.total_events if digest else 0,
                pdf_path=str(pdf_path) if pdf_path else None,
                html_path=str(html_path) if html_path else None,
                warnings=(list(digest.warnings) if digest else []) + extra_warnings,
                error_message=str(exc),
            )
        raise


def execute_with_retries(
    config: AppConfig,
    stop_event: threading.Event | None = None,
    trigger: str = "scheduled",
    history: JobHistoryStore | None = None,
) -> RunOutcome | None:
    """Run execute_monthly_print with configured retry attempts for sleeping printers."""
    attempts = config.schedule.retry_attempts
    delay_seconds = config.schedule.retry_delay_minutes * 60

    for attempt in range(1, attempts + 1):
        try:
            return execute_monthly_print(
                config,
                trigger=trigger,
                history=history,
            )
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


class SchedulerService:
    """Thread-safe background cron scheduler + manual job runner for the Web UI."""

    def __init__(
        self,
        config: AppConfig,
        history: JobHistoryStore,
        config_path: Path | None = None,
    ) -> None:
        self._config_lock = threading.RLock()
        self._run_lock = threading.Lock()
        self._config = config
        self.history = history
        self.config_path = config_path
        self._stop_event = threading.Event()
        self._wakeup_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._active_job_id: int | None = None

    @property
    def config(self) -> AppConfig:
        with self._config_lock:
            return self._config

    @property
    def is_running(self) -> bool:
        return self._run_lock.locked()

    @property
    def active_job_id(self) -> int | None:
        return self._active_job_id

    def reload_config(self, new_config: AppConfig) -> None:
        """Apply updated configuration and wake the scheduler loop to recompute next run."""
        with self._config_lock:
            self._config = new_config
        self._wakeup_event.set()
        logger.info(
            "Reloaded configuration (cron=%r, timezone=%s, printer=%s)",
            new_config.schedule.cron,
            new_config.timezone,
            new_config.printer.uri,
        )

    def next_run_at(self, now: datetime | None = None) -> datetime:
        cfg = self.config
        tz = cfg.tzinfo
        ref = now.astimezone(tz) if now else datetime.now(tz)
        return croniter(cfg.schedule.cron, ref).get_next(datetime)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._wakeup_event.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name="scheduled-print-cron",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wakeup_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=5.0)

    def _loop(self) -> None:
        cfg = self.config
        logger.info(
            "Background scheduler started (cron=%r, timezone=%s, printer=%s)",
            cfg.schedule.cron,
            cfg.timezone,
            cfg.printer.uri,
        )

        if cfg.schedule.run_on_startup:
            logger.info("run_on_startup=true; executing initial print now.")
            self._run_scheduled_cycle(trigger="startup")

        while not self._stop_event.is_set():
            self._wakeup_event.clear()
            cfg = self.config
            tz = cfg.tzinfo
            next_run = self.next_run_at()
            wait_seconds = max(1.0, (next_run - datetime.now(tz)).total_seconds())
            logger.info(
                "Next scheduled print: %s (in %.1f hours)",
                next_run.strftime("%Y-%m-%d %H:%M:%S %Z"),
                wait_seconds / 3600.0,
            )

            reconfigured = False
            while not self._stop_event.is_set():
                remaining = (next_run - datetime.now(tz)).total_seconds()
                if remaining <= 0:
                    break
                if self._wakeup_event.wait(timeout=min(remaining, 60.0)):
                    reconfigured = True
                    break

            if self._stop_event.is_set():
                break
            if reconfigured:
                continue

            self._run_scheduled_cycle(trigger="scheduled")

        logger.info("Background scheduler stopped.")

    def _run_scheduled_cycle(self, trigger: str) -> None:
        if not self._run_lock.acquire(blocking=False):
            logger.warning("Skipping %s print cycle because another job is already running.", trigger)
            return
        try:
            execute_with_retries(
                self.config,
                stop_event=self._stop_event,
                trigger=trigger,
                history=self.history,
            )
        finally:
            self._run_lock.release()

    def trigger_manual_run(
        self,
        *,
        month_override: str | None = None,
        dry_run: bool = False,
    ) -> int:
        """Start a manual print or dry-run asynchronously and return its history job ID."""
        if not self._run_lock.acquire(blocking=False):
            raise JobAlreadyRunningError("A print job is already running.")

        cfg = self.config
        tz = cfg.tzinfo
        now = datetime.now(tz)
        try:
            target_year, target_month = resolve_target_month(
                reference_date=now.date(),
                mode=cfg.schedule.target_month,
                override=month_override,
            )
        except Exception:
            self._run_lock.release()
            raise

        trigger = "manual_dry_run" if dry_run else "manual"
        job_id = self.history.create_job(
            started_at=now,
            trigger=trigger,
            target_month=f"{target_year:04d}-{target_month:02d}",
            target_month_label=f"{calendar.month_name[target_month]} {target_year}",
            printer_uri=cfg.printer.uri,
            printer_name=cfg.printer.name,
        )
        self._active_job_id = job_id

        def _worker() -> None:
            try:
                execute_monthly_print(
                    config=cfg,
                    month_override=f"{target_year:04d}-{target_month:02d}",
                    dry_run=dry_run,
                    now=now,
                    trigger=trigger,
                    history=self.history,
                    existing_job_id=job_id,
                )
            except Exception as exc:
                logger.error("Manual job #%d failed: %s", job_id, exc)
            finally:
                self._active_job_id = None
                self._run_lock.release()

        thread = threading.Thread(target=_worker, name=f"manual-print-{job_id}", daemon=True)
        thread.start()
        return job_id


def run_daemon(config: AppConfig) -> None:
    """Run the headless monthly cron loop until SIGINT or SIGTERM is received."""
    stop_event = threading.Event()
    history = JobHistoryStore(resolve_db_path(config.web.db_path, config.page.archive_dir))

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
        execute_with_retries(config, stop_event=stop_event, trigger="startup", history=history)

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

        execute_with_retries(config, stop_event=stop_event, trigger="scheduled", history=history)

    logger.info("scheduled-print daemon stopped.")
