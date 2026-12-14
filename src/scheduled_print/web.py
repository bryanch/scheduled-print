"""FastAPI Web UI and REST API for scheduled-print."""

from __future__ import annotations

import logging
import os
import secrets
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlencode

import yaml
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from jinja2 import Environment, PackageLoader, select_autoescape
from pydantic import BaseModel, Field, ValidationError

from scheduled_print import __version__
from scheduled_print.calendar_client import build_month_digest
from scheduled_print.config import (
    AppConfig,
    CalendarFeedConfig,
    GoogleAuthConfig,
    PageConfig,
    PrinterConfig,
    ScheduleConfig,
    expand_env_vars,
    mask_url_secret,
    resolve_target_month,
    save_config,
)
from scheduled_print.google_auth import (
    GoogleAuthError,
    build_google_auth_url,
    delete_tokens,
    exchange_code_for_tokens,
    list_google_calendars,
    load_tokens,
    resolve_token_path,
)
from scheduled_print.history import JobHistoryStore, resolve_db_path
from scheduled_print.ipp_client import IPPClient, negotiate_document_format
from scheduled_print.renderer import render_html, render_pdf
from scheduled_print.scheduler import JobAlreadyRunningError, SchedulerService

logger = logging.getLogger(__name__)


class TriggerJobRequest(BaseModel):
    month: str | None = None
    dry_run: bool = False


class UpdateRawConfigRequest(BaseModel):
    yaml_text: str


class PrinterCheckRequest(BaseModel):
    uri: str | None = None
    verify_tls: bool | None = None
    timeout_seconds: float | None = None
    username: str | None = None
    password: str | None = None


class PrinterFormPayload(BaseModel):
    uri: str = ""
    name: str = ""
    document_format: Literal[
        "auto", "application/pdf", "image/pwg-raster", "image/jpeg"
    ] = "auto"
    color_mode: Literal["color", "auto", "monochrome"] = "color"
    verify_tls: bool = False
    timeout_seconds: float = 30.0
    username: str | None = None
    password: str | None = None
    clear_password: bool = False


class CalendarFormPayload(BaseModel):
    name: str
    type: Literal["ics", "google"] = "ics"
    url: str | None = None
    path: str | None = None
    calendar_id: str | None = None
    username: str | None = None
    password: str | None = None
    clear_password: bool = False
    bearer_token: str | None = None
    clear_bearer_token: bool = False
    color: str | None = None
    highlight: bool = False
    include_in_recap: bool = True


class GoogleAuthFormPayload(BaseModel):
    client_id: str = ""
    client_secret: str = ""
    clear_client_secret: bool = False
    redirect_uri: str = ""


class StructuredConfigUpdateRequest(BaseModel):
    timezone: str
    schedule: ScheduleConfig
    printer: PrinterFormPayload
    page: PageConfig
    google_auth: GoogleAuthFormPayload = Field(default_factory=GoogleAuthFormPayload)
    calendars: list[CalendarFormPayload] = Field(default_factory=list)


def _is_config_writable(config_path: Path | None) -> bool:
    if config_path is None:
        return True  # In-memory demo mode allows interactive testing
    if config_path.exists():
        return os.access(config_path, os.W_OK)
    return config_path.parent.exists() and os.access(config_path.parent, os.W_OK)


def _safe_config_summary(config: AppConfig) -> dict[str, Any]:
    """Return a JSON-safe configuration snapshot with private URLs/passwords masked."""
    return {
        "timezone": config.timezone,
        "schedule": config.schedule.model_dump(mode="json"),
        "printer": {
            "uri": config.printer.uri,
            "name": config.printer.name,
            "configured": config.printer.is_configured,
            "document_format": config.printer.document_format,
            "color_mode": config.printer.color_mode,
            "verify_tls": config.printer.verify_tls,
            "timeout_seconds": config.printer.timeout_seconds,
            "has_auth": bool(config.printer.username),
        },
        "page": config.page.model_dump(mode="json"),
        "google_auth": {
            "configured": config.google_auth.is_configured,
            "connected": bool(load_tokens(resolve_token_path(config))),
        },
        "calendars": [
            {
                "name": cal.name,
                "type": cal.type,
                "source": (
                    cal.calendar_id
                    if cal.type == "google"
                    else (mask_url_secret(cal.url) if cal.url else cal.path)
                ),
                "source_type": "google" if cal.type == "google" else ("url" if cal.url else "file"),
                "has_auth": bool(cal.username or cal.bearer_token or cal.type == "google"),
                "color": cal.color,
                "highlight": cal.highlight,
                "include_in_recap": cal.include_in_recap,
            }
            for cal in config.calendars
        ],
    }


def _editable_config_payload(config: AppConfig, base_url: str) -> dict[str, Any]:
    """Return structured config suitable for populating the interactive Configuration form."""
    token_path = resolve_token_path(config)
    tokens = load_tokens(token_path)
    default_redirect = f"{base_url.rstrip('/')}/api/auth/google/callback"
    return {
        "timezone": config.timezone,
        "schedule": config.schedule.model_dump(mode="json"),
        "printer": {
            "uri": config.printer.uri,
            "name": config.printer.name,
            "document_format": config.printer.document_format,
            "color_mode": config.printer.color_mode,
            "verify_tls": config.printer.verify_tls,
            "timeout_seconds": config.printer.timeout_seconds,
            "username": config.printer.username or "",
            "has_password": bool(config.printer.password),
        },
        "page": config.page.model_dump(mode="json"),
        "google_auth": {
            "client_id": config.google_auth.client_id,
            "has_client_secret": bool(config.google_auth.client_secret),
            "redirect_uri": config.google_auth.redirect_uri,
            "default_redirect_uri": default_redirect,
            "is_configured": config.google_auth.is_configured,
            "connected": bool(tokens and (tokens.get("refresh_token") or tokens.get("access_token"))),
            "updated_at": tokens.get("updated_at") if tokens else None,
        },
        "calendars": [
            {
                "name": cal.name,
                "type": cal.type,
                "url": cal.url or "",
                "path": cal.path or "",
                "calendar_id": cal.calendar_id or "",
                "username": cal.username or "",
                "has_password": bool(cal.password),
                "has_bearer_token": bool(cal.bearer_token),
                "color": cal.color or "#0095D9",
                "highlight": cal.highlight,
                "include_in_recap": cal.include_in_recap,
            }
            for cal in config.calendars
        ],
    }


def _human_countdown(target: datetime, now: datetime) -> str:
    delta = max(0, int((target - now).total_seconds()))
    days, rem = divmod(delta, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours or days:
        parts.append(f"{hours}h")
    parts.append(f"{minutes}m")
    return " ".join(parts)


def create_app(
    config: AppConfig,
    *,
    config_path: Path | None = None,
    history: JobHistoryStore | None = None,
    start_scheduler: bool = True,
) -> FastAPI:
    """Create the FastAPI application with an integrated background cron scheduler."""
    store = history or JobHistoryStore(
        resolve_db_path(config.web.db_path, config.page.archive_dir)
    )
    service = SchedulerService(config=config, history=store, config_path=config_path)

    jinja_env = Environment(
        loader=PackageLoader("scheduled_print", "templates"),
        autoescape=select_autoescape(["html", "xml"]),
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if start_scheduler:
            service.start()
        try:
            yield
        finally:
            if start_scheduler:
                service.stop()

    app = FastAPI(
        title="scheduled-print",
        version=__version__,
        lifespan=lifespan,
    )
    app.state.scheduler = service
    app.state.history = store
    app.state.oauth_states: dict[str, str] = {}

    @app.get("/", response_class=HTMLResponse)
    def dashboard(_request: Request) -> HTMLResponse:
        template = jinja_env.get_template("dashboard.html")
        html = template.render(version=__version__)
        return HTMLResponse(content=html)

    @app.get("/api/status")
    def api_status() -> dict[str, Any]:
        cfg = service.config
        now = datetime.now(cfg.tzinfo)
        next_run = service.next_run_at(now=now)
        recent = store.list_jobs(limit=1)
        last_job = recent[0].to_dict() if recent else None
        target_year, target_month = resolve_target_month(
            now.date(),
            mode=cfg.schedule.target_month,
        )
        return {
            "version": __version__,
            "now": now.isoformat(),
            "timezone": cfg.timezone,
            "cron": cfg.schedule.cron,
            "next_run_at": next_run.isoformat(),
            "next_run_label": next_run.strftime("%b %d, %Y at %I:%M %p %Z").replace(" 0", " "),
            "next_run_in": _human_countdown(next_run, now),
            "default_target_month": f"{target_year:04d}-{target_month:02d}",
            "is_running": service.is_running,
            "active_job_id": service.active_job_id,
            "total_jobs": store.count_jobs(),
            "last_job": last_job,
            "config_path": str(config_path) if config_path else None,
            "config_writable": _is_config_writable(config_path),
            "printer_configured": cfg.printer.is_configured,
            "config": _safe_config_summary(cfg),
        }

    @app.get("/api/jobs")
    def api_list_jobs(
        limit: int = Query(default=30, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        jobs = store.list_jobs(limit=limit, offset=offset)
        return {
            "total": store.count_jobs(),
            "is_running": service.is_running,
            "active_job_id": service.active_job_id,
            "jobs": [job.to_dict() for job in jobs],
        }

    @app.get("/api/jobs/{job_id}")
    def api_get_job(job_id: int) -> dict[str, Any]:
        job = store.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"Job #{job_id} not found.")
        return job.to_dict()

    @app.get("/api/jobs/{job_id}/html", response_class=HTMLResponse)
    def api_job_html(job_id: int) -> HTMLResponse:
        job = store.get_job(job_id)
        if job is None or not job.html_path:
            raise HTTPException(status_code=404, detail="HTML archive not found for this job.")
        path = Path(job.html_path)
        if not path.exists():
            raise HTTPException(status_code=404, detail="Archived HTML file is missing on disk.")
        return HTMLResponse(content=path.read_text(encoding="utf-8"))

    @app.get("/api/jobs/{job_id}/pdf")
    def api_job_pdf(job_id: int) -> FileResponse:
        job = store.get_job(job_id)
        if job is None or not job.pdf_path:
            raise HTTPException(status_code=404, detail="PDF archive not found for this job.")
        path = Path(job.pdf_path)
        if not path.exists():
            raise HTTPException(status_code=404, detail="Archived PDF file is missing on disk.")
        return FileResponse(
            path=path,
            media_type="application/pdf",
            filename=f"scheduled-print-{job.target_month}-job-{job.id}.pdf",
        )

    @app.post("/api/jobs/run", status_code=202)
    def api_trigger_job(body: TriggerJobRequest) -> dict[str, Any]:
        if not body.dry_run and not service.config.printer.is_configured:
            raise HTTPException(
                status_code=400,
                detail="No printer configured yet. Open the Configuration tab to set a printer URI first.",
            )
        month_val = body.month.strip() if body.month else None
        try:
            job_id = service.trigger_manual_run(
                month_override=month_val,
                dry_run=body.dry_run,
            )
        except JobAlreadyRunningError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        return {
            "job_id": job_id,
            "status": "running",
            "dry_run": body.dry_run,
            "month": month_val,
        }

    def _run_printer_probe(printer_cfg: PrinterConfig) -> dict[str, Any]:
        if not printer_cfg.is_configured:
            return {
                "reachable": False,
                "configured": False,
                "uri": "",
                "error": "No printer configured yet. Enter a printer IPP URI in Configuration.",
            }
        client = IPPClient(printer_cfg)
        try:
            info = client.get_printer_attributes()
            negotiated = negotiate_document_format(
                printer_cfg.document_format,
                info.document_formats,
            )
            return {
                "reachable": True,
                "configured": True,
                "uri": info.uri,
                "name": info.name,
                "make_and_model": info.make_and_model,
                "state": info.state,
                "state_reasons": info.state_reasons,
                "color_supported": info.color_supported,
                "color_modes_supported": info.color_modes_supported,
                "document_formats": info.document_formats,
                "selected_format": negotiated,
                "markers": [
                    {
                        "name": m.name,
                        "level": m.level,
                        "color": m.color,
                    }
                    for m in info.markers
                ],
            }
        except Exception as exc:
            logger.warning("Printer check failed for %s: %s", printer_cfg.uri, exc)
            return {
                "reachable": False,
                "configured": True,
                "uri": printer_cfg.uri,
                "error": str(exc),
            }

    @app.get("/api/printer/check")
    def api_check_printer() -> dict[str, Any]:
        return _run_printer_probe(service.config.printer)

    @app.post("/api/printer/check")
    def api_check_printer_custom(body: PrinterCheckRequest) -> dict[str, Any]:
        base = service.config.printer
        try:
            probe_cfg = PrinterConfig(
                uri=(body.uri if body.uri is not None else base.uri),
                name=base.name,
                document_format=base.document_format,
                color_mode=base.color_mode,
                verify_tls=(
                    body.verify_tls if body.verify_tls is not None else base.verify_tls
                ),
                timeout_seconds=(
                    body.timeout_seconds
                    if body.timeout_seconds is not None
                    else base.timeout_seconds
                ),
                username=(
                    body.username if body.username is not None else base.username
                ),
                password=(
                    body.password if body.password else base.password
                ),
            )
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return _run_printer_probe(probe_cfg)

    @app.get("/api/calendars/check")
    def api_check_calendars(month: str | None = Query(default=None)) -> dict[str, Any]:
        cfg = service.config
        now = datetime.now(cfg.tzinfo)
        try:
            target_year, target_month = resolve_target_month(
                now.date(),
                mode=cfg.schedule.target_month,
                override=month,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        digest = build_month_digest(cfg, target_year, target_month, now=now)
        return {
            "target_month": f"{target_year:04d}-{target_month:02d}",
            "target_month_label": f"{digest.target_month_name} {digest.target_year}",
            "prev_month_label": f"{digest.prev_month_name} {digest.prev_year}",
            "feeds": [
                {
                    "name": item.name,
                    "color": item.color,
                    "upcoming_count": item.upcoming_count,
                    "recap_count": item.recap_count,
                    "failed": item.failed,
                }
                for item in digest.legend
            ],
            "highlights_count": len(digest.highlights),
            "recap_total": digest.recap_stats.total_events,
            "warnings": digest.warnings,
        }

    @app.get("/api/preview/html", response_class=HTMLResponse)
    def api_preview_html(month: str | None = Query(default=None)) -> HTMLResponse:
        cfg = service.config
        now = datetime.now(cfg.tzinfo)
        try:
            target_year, target_month = resolve_target_month(
                now.date(),
                mode=cfg.schedule.target_month,
                override=month,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        digest = build_month_digest(
            cfg,
            target_year,
            target_month,
            now=now,
            printer_label=cfg.printer.name or cfg.printer.uri or "Not configured",
        )
        return HTMLResponse(content=render_html(digest, cfg.page))

    @app.get("/api/preview/pdf")
    def api_preview_pdf(month: str | None = Query(default=None)) -> Response:
        cfg = service.config
        now = datetime.now(cfg.tzinfo)
        try:
            target_year, target_month = resolve_target_month(
                now.date(),
                mode=cfg.schedule.target_month,
                override=month,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        digest = build_month_digest(
            cfg,
            target_year,
            target_month,
            now=now,
            printer_label=cfg.printer.name or cfg.printer.uri or "Not configured",
        )
        html = render_html(digest, cfg.page)
        try:
            pdf_bytes = render_pdf(html)
        except OSError as exc:
            raise HTTPException(
                status_code=503,
                detail=f"PDF rendering unavailable in this environment: {exc}",
            ) from exc
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={
                "Content-Disposition": (
                    f'inline; filename="preview-{target_year:04d}-{target_month:02d}.pdf"'
                )
            },
        )

    @app.get("/api/config")
    def api_get_config(request: Request) -> dict[str, Any]:
        return {
            "path": str(config_path) if config_path else None,
            "writable": _is_config_writable(config_path),
            "persisted": config_path is not None,
            "config": _editable_config_payload(service.config, str(request.base_url)),
        }

    @app.put("/api/config")
    def api_update_config(
        request: Request,
        body: StructuredConfigUpdateRequest,
    ) -> dict[str, Any]:
        if config_path is not None and not _is_config_writable(config_path):
            raise HTTPException(
                status_code=403,
                detail="config.yaml is mounted read-only. Mount it read-write to save from the Web UI.",
            )

        current = service.config
        # Preserve existing secrets when omitted/blank in form submissions.
        printer_password = (
            None
            if body.printer.clear_password
            else (body.printer.password or current.printer.password)
        )
        google_secret = (
            ""
            if body.google_auth.clear_client_secret
            else (body.google_auth.client_secret or current.google_auth.client_secret)
        )

        existing_by_name = {c.name: c for c in current.calendars}
        new_calendars: list[CalendarFeedConfig] = []
        try:
            for item in body.calendars:
                prev = existing_by_name.get(item.name)
                cal_password = (
                    None
                    if item.clear_password
                    else (item.password or (prev.password if prev else None))
                )
                cal_bearer = (
                    None
                    if item.clear_bearer_token
                    else (item.bearer_token or (prev.bearer_token if prev else None))
                )
                new_calendars.append(
                    CalendarFeedConfig(
                        name=item.name,
                        type=item.type,
                        url=item.url if item.type == "ics" else None,
                        path=item.path if item.type == "ics" else None,
                        calendar_id=item.calendar_id if item.type == "google" else None,
                        username=item.username if item.type == "ics" else None,
                        password=cal_password if item.type == "ics" else None,
                        bearer_token=cal_bearer if item.type == "ics" else None,
                        color=item.color,
                        highlight=item.highlight,
                        include_in_recap=item.include_in_recap,
                    )
                )

            validated = AppConfig(
                timezone=body.timezone,
                schedule=body.schedule,
                printer=PrinterConfig(
                    uri=body.printer.uri,
                    name=body.printer.name,
                    document_format=body.printer.document_format,
                    color_mode=body.printer.color_mode,
                    verify_tls=body.printer.verify_tls,
                    timeout_seconds=body.printer.timeout_seconds,
                    username=body.printer.username or None,
                    password=printer_password,
                ),
                page=body.page,
                web=current.web,
                google_auth=GoogleAuthConfig(
                    client_id=body.google_auth.client_id.strip(),
                    client_secret=google_secret.strip(),
                    redirect_uri=body.google_auth.redirect_uri.strip(),
                    token_path=current.google_auth.token_path,
                ),
                calendars=new_calendars,
            )
        except (ValidationError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        if config_path is not None:
            save_config(validated, config_path)
        service.reload_config(validated)

        return {
            "saved": True,
            "persisted": config_path is not None,
            "config": _editable_config_payload(validated, str(request.base_url)),
            "next_run_at": service.next_run_at().isoformat(),
        }

    @app.get("/api/config/raw")
    def api_get_raw_config() -> dict[str, Any]:
        writable = config_path is not None and _is_config_writable(config_path)
        if config_path and config_path.exists():
            yaml_text = config_path.read_text(encoding="utf-8")
        else:
            yaml_text = yaml.safe_dump(
                service.config.model_dump(mode="json", exclude_none=True),
                sort_keys=False,
                allow_unicode=True,
            )
        return {
            "path": str(config_path) if config_path else None,
            "writable": writable,
            "yaml_text": yaml_text,
        }

    @app.put("/api/config/raw")
    def api_update_raw_config(body: UpdateRawConfigRequest) -> dict[str, Any]:
        if config_path is None or not _is_config_writable(config_path):
            raise HTTPException(
                status_code=403,
                detail=(
                    "Configuration file is not writable. Mount config.yaml read-write "
                    "in docker-compose.yml to edit raw YAML from the Web UI."
                ),
            )
        try:
            raw_data = yaml.safe_load(body.yaml_text) or {}
            if not isinstance(raw_data, dict):
                raise ValueError("Configuration root must be a YAML mapping.")
            expanded = expand_env_vars(raw_data)
            validated = AppConfig.model_validate(expanded)
        except (yaml.YAMLError, ValidationError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(body.yaml_text, encoding="utf-8")
        service.reload_config(validated)

        return {
            "saved": True,
            "config": _safe_config_summary(validated),
            "next_run_at": service.next_run_at().isoformat(),
        }

    # ------------------------------------------------------------------
    # Google Calendar OAuth 2.0 endpoints
    # ------------------------------------------------------------------
    def _effective_google_redirect_uri(request: Request) -> str:
        custom = service.config.google_auth.redirect_uri.strip()
        if custom:
            return custom
        return f"{str(request.base_url).rstrip('/')}/api/auth/google/callback"

    @app.get("/api/auth/google/status")
    def api_google_status(request: Request) -> dict[str, Any]:
        cfg = service.config
        tokens = load_tokens(resolve_token_path(cfg))
        return {
            "is_configured": cfg.google_auth.is_configured,
            "connected": bool(tokens and (tokens.get("refresh_token") or tokens.get("access_token"))),
            "redirect_uri": _effective_google_redirect_uri(request),
            "updated_at": tokens.get("updated_at") if tokens else None,
        }

    @app.get("/api/auth/google/start")
    def api_google_start(request: Request) -> RedirectResponse:
        cfg = service.config
        if not cfg.google_auth.is_configured:
            raise HTTPException(
                status_code=400,
                detail="Save your Google OAuth Client ID and Client Secret first.",
            )
        state_token = secrets.token_urlsafe(24)
        redirect_uri = _effective_google_redirect_uri(request)
        app.state.oauth_states[state_token] = redirect_uri
        auth_url = build_google_auth_url(
            client_id=cfg.google_auth.client_id,
            redirect_uri=redirect_uri,
            state=state_token,
        )
        return RedirectResponse(url=auth_url, status_code=302)

    @app.get("/api/auth/google/callback")
    def api_google_callback(
        code: str | None = Query(default=None),
        state: str | None = Query(default=None),
        error: str | None = Query(default=None),
    ) -> RedirectResponse:
        if error:
            qs = urlencode({"tab": "config", "google_error": error})
            return RedirectResponse(url=f"/?{qs}", status_code=302)

        if not code or not state or state not in app.state.oauth_states:
            qs = urlencode({"tab": "config", "google_error": "Invalid or expired OAuth state."})
            return RedirectResponse(url=f"/?{qs}", status_code=302)

        redirect_uri = app.state.oauth_states.pop(state)
        cfg = service.config
        try:
            exchange_code_for_tokens(
                client_id=cfg.google_auth.client_id,
                client_secret=cfg.google_auth.client_secret,
                redirect_uri=redirect_uri,
                code=code,
                token_path=resolve_token_path(cfg),
            )
        except GoogleAuthError as exc:
            qs = urlencode({"tab": "config", "google_error": str(exc)})
            return RedirectResponse(url=f"/?{qs}", status_code=302)

        return RedirectResponse(url="/?tab=config&google=connected", status_code=302)

    @app.post("/api/auth/google/disconnect")
    def api_google_disconnect() -> dict[str, Any]:
        delete_tokens(resolve_token_path(service.config))
        return {"disconnected": True}

    @app.get("/api/auth/google/calendars")
    def api_google_calendars() -> dict[str, Any]:
        try:
            cals = list_google_calendars(service.config)
        except GoogleAuthError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "calendars": [
                {
                    "calendar_id": c.calendar_id,
                    "summary": c.summary,
                    "primary": c.primary,
                    "background_color": c.background_color,
                    "access_role": c.access_role,
                }
                for c in cals
            ]
        }

    return app
