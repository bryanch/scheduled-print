"""SQLite persistence for past print & dry-run job history."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal

JobTrigger = Literal["scheduled", "manual", "manual_dry_run", "startup", "cli"]
JobStatus = Literal["running", "success", "dry_run", "failed"]

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS print_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    trigger TEXT NOT NULL,
    status TEXT NOT NULL,
    target_month TEXT NOT NULL,
    target_month_label TEXT NOT NULL,
    printer_uri TEXT NOT NULL,
    printer_name TEXT DEFAULT '',
    document_format TEXT DEFAULT '',
    bytes_sent INTEGER DEFAULT 0,
    ipp_job_id INTEGER,
    events_upcoming INTEGER DEFAULT 0,
    events_recap INTEGER DEFAULT 0,
    pdf_path TEXT,
    html_path TEXT,
    warnings_json TEXT DEFAULT '[]',
    error_message TEXT
);
CREATE INDEX IF NOT EXISTS idx_print_jobs_started_at ON print_jobs(started_at DESC);
"""


@dataclass
class JobRecord:
    """Single historical run of scheduled-print."""

    id: int
    started_at: str
    finished_at: str | None
    trigger: str
    status: str
    target_month: str
    target_month_label: str
    printer_uri: str
    printer_name: str = ""
    document_format: str = ""
    bytes_sent: int = 0
    ipp_job_id: int | None = None
    events_upcoming: int = 0
    events_recap: int = 0
    pdf_path: str | None = None
    html_path: str | None = None
    warnings: list[str] = field(default_factory=list)
    error_message: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "trigger": self.trigger,
            "status": self.status,
            "target_month": self.target_month,
            "target_month_label": self.target_month_label,
            "printer_uri": self.printer_uri,
            "printer_name": self.printer_name,
            "document_format": self.document_format,
            "bytes_sent": self.bytes_sent,
            "ipp_job_id": self.ipp_job_id,
            "events_upcoming": self.events_upcoming,
            "events_recap": self.events_recap,
            "has_pdf": bool(self.pdf_path and Path(self.pdf_path).exists()),
            "has_html": bool(self.html_path and Path(self.html_path).exists()),
            "warnings": self.warnings,
            "error_message": self.error_message,
        }


def resolve_db_path(explicit_db_path: str | None, archive_dir: str | None) -> Path:
    """Choose a persistent SQLite path that works in both Docker and local runs."""
    if explicit_db_path:
        return Path(explicit_db_path)
    if archive_dir:
        return Path(archive_dir) / "history.db"
    return Path("output/history.db")


class JobHistoryStore:
    """Thread-safe SQLite store for print job history."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(_SCHEMA_SQL)

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> JobRecord:
        raw_warnings = row["warnings_json"] or "[]"
        try:
            warnings = json.loads(raw_warnings)
            if not isinstance(warnings, list):
                warnings = []
        except json.JSONDecodeError:
            warnings = []
        return JobRecord(
            id=int(row["id"]),
            started_at=str(row["started_at"]),
            finished_at=row["finished_at"],
            trigger=str(row["trigger"]),
            status=str(row["status"]),
            target_month=str(row["target_month"]),
            target_month_label=str(row["target_month_label"]),
            printer_uri=str(row["printer_uri"]),
            printer_name=str(row["printer_name"] or ""),
            document_format=str(row["document_format"] or ""),
            bytes_sent=int(row["bytes_sent"] or 0),
            ipp_job_id=row["ipp_job_id"],
            events_upcoming=int(row["events_upcoming"] or 0),
            events_recap=int(row["events_recap"] or 0),
            pdf_path=row["pdf_path"],
            html_path=row["html_path"],
            warnings=[str(w) for w in warnings],
            error_message=row["error_message"],
        )

    def create_job(
        self,
        *,
        started_at: datetime,
        trigger: str,
        target_month: str,
        target_month_label: str,
        printer_uri: str,
        printer_name: str = "",
    ) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO print_jobs (
                    started_at, trigger, status, target_month, target_month_label,
                    printer_uri, printer_name
                ) VALUES (?, ?, 'running', ?, ?, ?, ?)
                """,
                (
                    started_at.isoformat(),
                    trigger,
                    target_month,
                    target_month_label,
                    printer_uri,
                    printer_name,
                ),
            )
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

    def complete_job(
        self,
        job_id: int,
        *,
        finished_at: datetime,
        status: JobStatus,
        printer_name: str = "",
        document_format: str = "",
        bytes_sent: int = 0,
        ipp_job_id: int | None = None,
        events_upcoming: int = 0,
        events_recap: int = 0,
        pdf_path: str | None = None,
        html_path: str | None = None,
        warnings: list[str] | None = None,
        error_message: str | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE print_jobs
                SET finished_at = ?,
                    status = ?,
                    printer_name = COALESCE(NULLIF(?, ''), printer_name),
                    document_format = ?,
                    bytes_sent = ?,
                    ipp_job_id = ?,
                    events_upcoming = ?,
                    events_recap = ?,
                    pdf_path = ?,
                    html_path = ?,
                    warnings_json = ?,
                    error_message = ?
                WHERE id = ?
                """,
                (
                    finished_at.isoformat(),
                    status,
                    printer_name,
                    document_format,
                    bytes_sent,
                    ipp_job_id,
                    events_upcoming,
                    events_recap,
                    pdf_path,
                    html_path,
                    json.dumps(warnings or []),
                    error_message,
                    job_id,
                ),
            )

    def list_jobs(self, limit: int = 50, offset: int = 0) -> list[JobRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM print_jobs
                ORDER BY started_at DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ).fetchall()
            return [self._row_to_record(r) for r in rows]

    def get_job(self, job_id: int) -> JobRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM print_jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            return self._row_to_record(row) if row else None

    def count_jobs(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM print_jobs").fetchone()
            return int(row["cnt"]) if row else 0
