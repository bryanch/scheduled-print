"""Command-line interface for scheduled-print."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import datetime
from pathlib import Path

from scheduled_print import __version__
from scheduled_print.calendar_client import build_month_digest
from scheduled_print.config import (
    AppConfig,
    CalendarFeedConfig,
    PageConfig,
    load_config,
    resolve_target_month,
)
from scheduled_print.history import JobHistoryStore, resolve_db_path
from scheduled_print.ipp_client import IPPClient, negotiate_document_format
from scheduled_print.renderer import convert_pdf_to_jpeg, render_html, render_pdf
from scheduled_print.scheduler import execute_monthly_print, run_daemon


def _configure_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def _find_example_ics(filename: str) -> Path:
    candidates = [
        Path("/app/examples") / filename,
        Path(__file__).resolve().parents[2] / "examples" / filename,
        Path("examples") / filename,
    ]
    for path in candidates:
        if path.exists():
            return path
    raise FileNotFoundError(f"Could not locate examples/{filename} for demo mode.")


def _load_or_demo_config(config_path: str | None, demo: bool) -> AppConfig:
    if demo:
        calendars = [
            CalendarFeedConfig(
                name="Family & Home",
                path=str(_find_example_ics("sample.ics")),
                color="#0095D9",
                highlight=False,
                include_in_recap=True,
            ),
        ]
        try:
            calendars.append(
                CalendarFeedConfig(
                    name="Holidays & Milestones",
                    path=str(_find_example_ics("sample_highlights.ics")),
                    color="#E6007E",
                    highlight=True,
                    include_in_recap=True,
                )
            )
        except FileNotFoundError:
            pass
        return AppConfig(
            page=PageConfig(archive_dir="output"),
            calendars=calendars,
        )
    return load_config(config_path)


def _cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from scheduled_print.config import save_config
    from scheduled_print.web import create_app

    resolved_config_path: Path | None = None
    if args.demo:
        config = _load_or_demo_config(args.config, demo=True)
    else:
        resolved_config_path = Path(
            args.config or os.environ.get("SCHEDULED_PRINT_CONFIG", "config.yaml")
        )
        if resolved_config_path.exists():
            config = load_config(resolved_config_path)
        else:
            # First-boot friendly: auto-create starter config with empty printer URI
            # so the user can configure everything right in the Web UI.
            archive_default = "/data/output" if Path("/data").exists() else "output"
            config = AppConfig(page=PageConfig(archive_dir=archive_default))
            try:
                save_config(config, resolved_config_path)
                logging.getLogger(__name__).info(
                    "Created starter config at %s (configure printer & calendars in Web UI)",
                    resolved_config_path,
                )
            except OSError as exc:
                logging.getLogger(__name__).warning(
                    "Could not create %s (%s); starting with in-memory defaults.",
                    resolved_config_path,
                    exc,
                )
                resolved_config_path = None

    host = args.host or config.web.host
    port = args.port or config.web.port

    app = create_app(
        config=config,
        config_path=resolved_config_path,
        start_scheduler=not args.no_scheduler,
    )
    uvicorn.run(app, host=host, port=port, log_level="debug" if args.verbose else "info")
    return 0


def _cmd_daemon(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    run_daemon(config)
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    config = _load_or_demo_config(args.config, demo=args.demo)
    archive_dir = args.save_dir if args.save_dir is not None else config.page.archive_dir
    history = JobHistoryStore(resolve_db_path(config.web.db_path, archive_dir))
    outcome = execute_monthly_print(
        config=config,
        month_override=args.month,
        dry_run=args.dry_run,
        archive_dir_override=args.save_dir,
        trigger="cli",
        history=history,
    )
    if outcome.archived_path:
        print(f"Archived PDF: {outcome.archived_path}")
    elif outcome.html_path:
        print(f"Archived HTML: {outcome.html_path}")
    if outcome.print_result:
        r = outcome.print_result
        print(
            f"Printed successfully! Job ID: {r.job_id} | Format: {r.document_format} "
            f"| Size: {r.bytes_sent:,} bytes | Status: {r.status_message}"
        )
    else:
        print(
            f"Dry run complete for {outcome.digest.target_month_name} "
            f"{outcome.digest.target_year} ({len(outcome.pdf_bytes):,} bytes PDF)."
        )
    return 0


def _cmd_preview(args: argparse.Namespace) -> int:
    config = _load_or_demo_config(args.config, demo=args.demo)
    now = datetime.now(config.tzinfo)
    target_year, target_month = resolve_target_month(
        reference_date=now.date(),
        mode=config.schedule.target_month,
        override=args.month,
    )
    digest = build_month_digest(
        config=config,
        target_year=target_year,
        target_month=target_month,
        now=now,
        printer_label=config.printer.name or config.printer.uri,
    )
    html = render_html(digest, config.page)

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fmt = args.format
    if fmt == "auto":
        suffix = out_path.suffix.lower()
        if suffix in (".htm", ".html"):
            fmt = "html"
        elif suffix in (".jpg", ".jpeg"):
            fmt = "jpeg"
        else:
            fmt = "pdf"

    if fmt == "html":
        out_path.write_text(html, encoding="utf-8")
    elif fmt == "pdf":
        out_path.write_bytes(render_pdf(html))
    elif fmt == "jpeg":
        out_path.write_bytes(convert_pdf_to_jpeg(render_pdf(html)))
    else:
        raise ValueError(f"Unsupported preview format: {fmt}")

    print(
        f"Generated {fmt.upper()} preview for {digest.target_month_name} {digest.target_year}: "
        f"{out_path} ({out_path.stat().st_size:,} bytes)"
    )
    return 0


def _cmd_check_printer(args: argparse.Namespace) -> int:
    if args.uri:
        try:
            config = load_config(args.config)
        except FileNotFoundError:
            config = AppConfig()
        config.printer.uri = args.uri
    else:
        config = load_config(args.config)

    client = IPPClient(config.printer)
    info = client.get_printer_attributes()
    negotiated = negotiate_document_format(
        config.printer.document_format,
        info.document_formats,
    )

    print(f"Printer URI:        {info.uri}")
    print(f"HTTP Endpoint:      {client.http_url}")
    print(f"Name:               {info.name or '(not reported)'}")
    print(f"Make & Model:       {info.make_and_model or '(not reported)'}")
    print(f"State:              {info.state} ({', '.join(info.state_reasons) or 'none'})")
    print(f"Color Supported:    {info.color_supported}")
    print(f"Color Modes:        {', '.join(info.color_modes_supported) or '(not reported)'}")
    print(f"Supported Formats:  {', '.join(info.document_formats) or '(not reported)'}")
    print(f"Selected Format:    {negotiated}")
    if info.markers:
        print("Ink / Toner Levels:")
        for marker in info.markers:
            lvl = f"{marker.level}%" if marker.level is not None and marker.level >= 0 else "unknown"
            color_suffix = f" ({marker.color})" if marker.color else ""
            print(f"  - {marker.name}{color_suffix}: {lvl}")
    else:
        print("Ink / Toner Levels: (not reported by printer)")
    return 0


def _cmd_check_calendars(args: argparse.Namespace) -> int:
    config = _load_or_demo_config(args.config, demo=args.demo)
    now = datetime.now(config.tzinfo)
    target_year, target_month = resolve_target_month(
        reference_date=now.date(),
        mode=config.schedule.target_month,
        override=args.month,
    )
    digest = build_month_digest(config, target_year, target_month, now=now)

    print(f"Upcoming Month: {digest.target_month_name} {digest.target_year}")
    print(f"Recap Month:    {digest.prev_month_name} {digest.prev_year}")
    print("\nFeeds:")
    for item in digest.legend:
        status = "FAILED" if item.failed else "OK"
        print(
            f"  - {item.name} [{item.color}] ({status}): "
            f"{item.upcoming_count} upcoming, {item.recap_count} recap"
        )

    print(f"\nUpcoming Highlights ({len(digest.highlights)}):")
    for ev in digest.highlights:
        print(f"  - {ev.start_date} | {ev.time_label:8s} | {ev.title} ({ev.calendar_name})")

    print(
        f"\nLast Month Recap ({len(digest.recap_events)} shown"
        + (f", +{digest.recap_overflow_count} more" if digest.recap_overflow_count else "")
        + "):"
    )
    for ev in digest.recap_events:
        print(f"  - {ev.start_date} | {ev.time_label:8s} | {ev.title} ({ev.calendar_name})")

    if digest.warnings:
        print("\nWarnings:")
        for warning in digest.warnings:
            print(f"  ! {warning}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scheduled-print",
        description="Monthly NAS printer nozzle-care digest & calendar printer over IPP.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "-c",
        "--config",
        default=None,
        help="Path to config.yaml (defaults to $SCHEDULED_PRINT_CONFIG or ./config.yaml)",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")

    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser(
        "serve",
        help="Start the Web UI dashboard alongside the monthly cron scheduler (default in Docker)",
    )
    p_serve.add_argument("--host", default=None, help="Bind host (default from config or 0.0.0.0)")
    p_serve.add_argument("--port", type=int, default=None, help="Bind port (default from config or 8080)")
    p_serve.add_argument("--demo", action="store_true", help="Run with bundled sample calendars instead of config.yaml")
    p_serve.add_argument("--no-scheduler", action="store_true", help="Serve Web UI only without starting background cron")
    p_serve.set_defaults(func=_cmd_serve)

    p_daemon = sub.add_parser("daemon", help="Run the headless monthly cron scheduler without Web UI")
    p_daemon.set_defaults(func=_cmd_daemon)

    p_run = sub.add_parser("run", help="Immediately generate and print the monthly page")
    p_run.add_argument("--month", default=None, help="Override coming month (YYYY-MM)")
    p_run.add_argument("--dry-run", action="store_true", help="Generate & archive PDF without printing")
    p_run.add_argument("--demo", action="store_true", help="Use bundled sample.ics instead of config.yaml")
    p_run.add_argument("--save-dir", default=None, help="Override PDF archive directory")
    p_run.set_defaults(func=_cmd_run)

    p_preview = sub.add_parser("preview", help="Render a preview file (PDF, HTML, or JPEG) without printing")
    p_preview.add_argument("-o", "--output", default="output/preview.pdf", help="Output file path")
    p_preview.add_argument(
        "-f",
        "--format",
        choices=["auto", "pdf", "html", "jpeg"],
        default="auto",
        help="Output format (default: inferred from output filename)",
    )
    p_preview.add_argument("--month", default=None, help="Override coming month (YYYY-MM)")
    p_preview.add_argument("--demo", action="store_true", help="Use bundled sample.ics instead of config.yaml")
    p_preview.set_defaults(func=_cmd_preview)

    p_printer = sub.add_parser("check-printer", help="Verify IPP printer connectivity, formats, and ink levels")
    p_printer.add_argument("--uri", default=None, help="Override printer IPP URI from config.yaml")
    p_printer.set_defaults(func=_cmd_check_printer)

    p_cal = sub.add_parser("check-calendars", help="Fetch ICS feeds and list upcoming/recap events")
    p_cal.add_argument("--month", default=None, help="Override coming month (YYYY-MM)")
    p_cal.add_argument("--demo", action="store_true", help="Use bundled sample.ics instead of config.yaml")
    p_cal.set_defaults(func=_cmd_check_calendars)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _configure_logging(args.verbose)
    try:
        return args.func(args)
    except Exception as exc:
        logging.getLogger(__name__).error("%s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
