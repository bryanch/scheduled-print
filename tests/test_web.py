"""Unit and API tests for the job history store and FastAPI Web UI."""

from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from scheduled_print.config import AppConfig, CalendarFeedConfig, PageConfig, mask_url_secret
from scheduled_print.history import JobHistoryStore
from scheduled_print.web import create_app


def test_mask_url_secret_redacts_private_segments() -> None:
    url = "https://calendar.google.com/calendar/ical/user%40gmail.com/private-abcdef1234567890/basic.ics?token=xyz"
    masked = mask_url_secret(url)
    assert masked is not None
    assert "abcdef1234567890" not in masked
    assert "token=xyz" not in masked
    assert masked.startswith("https://calendar.google.com/calendar/")
    assert "basic.ics" in masked


def test_history_store_lifecycle(tmp_path: Path) -> None:
    store = JobHistoryStore(tmp_path / "history.db")
    tz = ZoneInfo("America/Los_Angeles")
    started = datetime(2027, 1, 1, 9, 0, tzinfo=tz)

    job_id = store.create_job(
        started_at=started,
        trigger="scheduled",
        target_month="2027-01",
        target_month_label="January 2027",
        printer_uri="ipp://192.168.1.50:631/ipp/print",
    )
    assert store.count_jobs() == 1
    running = store.get_job(job_id)
    assert running is not None
    assert running.status == "running"

    store.complete_job(
        job_id,
        finished_at=datetime(2027, 1, 1, 9, 0, 12, tzinfo=tz),
        status="success",
        printer_name="Home Inkjet",
        document_format="application/pdf",
        bytes_sent=42100,
        ipp_job_id=7,
        events_upcoming=10,
        events_recap=12,
        warnings=["Minor note"],
    )

    done = store.get_job(job_id)
    assert done is not None
    assert done.status == "success"
    assert done.ipp_job_id == 7
    assert done.printer_name == "Home Inkjet"
    assert done.warnings == ["Minor note"]


def _make_test_app(tmp_path: Path) -> tuple[TestClient, Path]:
    sample_ics = Path(__file__).resolve().parents[1] / "examples" / "sample.ics"
    archive_dir = tmp_path / "output"
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        f"""timezone: "America/Los_Angeles"
schedule:
  cron: "0 9 1 * *"
printer:
  uri: "ipp://192.168.1.50:631/ipp/print"
page:
  archive_dir: "{archive_dir.as_posix()}"
calendars:
  - name: "Family"
    path: "{sample_ics.as_posix()}"
    color: "#0095D9"
    highlight: true
""",
        encoding="utf-8",
    )
    config = AppConfig(
        timezone="America/Los_Angeles",
        page=PageConfig(archive_dir=str(archive_dir)),
        calendars=[
            CalendarFeedConfig(
                name="Family",
                path=str(sample_ics),
                color="#0095D9",
                highlight=True,
            )
        ],
    )
    history = JobHistoryStore(archive_dir / "history.db")
    app = create_app(
        config=config,
        config_path=cfg_path,
        history=history,
        start_scheduler=False,
    )
    return TestClient(app), cfg_path


def test_web_dashboard_status_preview_and_calendars(tmp_path: Path) -> None:
    client, _ = _make_test_app(tmp_path)

    res_root = client.get("/")
    assert res_root.status_code == 200
    assert "scheduled-print" in res_root.text
    assert "Past Job History" in res_root.text

    res_status = client.get("/api/status")
    assert res_status.status_code == 200
    status = res_status.json()
    assert status["cron"] == "0 9 1 * *"
    assert status["config_writable"] is True
    assert status["total_jobs"] == 0

    res_cal = client.get("/api/calendars/check?month=2027-01")
    assert res_cal.status_code == 200
    cal_data = res_cal.json()
    assert cal_data["target_month"] == "2027-01"
    assert cal_data["feeds"][0]["upcoming_count"] > 0

    res_prev = client.get("/api/preview/html?month=2027-01")
    assert res_prev.status_code == 200
    assert "January" in res_prev.text
    assert "Nozzle Care" in res_prev.text


def test_web_manual_dry_run_records_history_and_serves_html(tmp_path: Path) -> None:
    client, _ = _make_test_app(tmp_path)

    res = client.post("/api/jobs/run", json={"month": "2027-01", "dry_run": True})
    assert res.status_code == 202
    job_id = res.json()["job_id"]

    # Wait briefly for background worker thread to finish
    job_data = None
    for _ in range(50):
        detail = client.get(f"/api/jobs/{job_id}").json()
        if detail["status"] != "running":
            job_data = detail
            break
        time.sleep(0.05)

    assert job_data is not None
    assert job_data["status"] == "dry_run"
    assert job_data["target_month"] == "2027-01"
    assert job_data["has_html"] is True

    html_res = client.get(f"/api/jobs/{job_id}/html")
    assert html_res.status_code == 200
    assert "January" in html_res.text

    list_res = client.get("/api/jobs")
    assert list_res.status_code == 200
    assert list_res.json()["total"] == 1


def test_web_config_editor_validates_and_reloads(tmp_path: Path) -> None:
    client, cfg_path = _make_test_app(tmp_path)

    raw_res = client.get("/api/config/raw")
    assert raw_res.status_code == 200
    original_yaml = raw_res.json()["yaml_text"]
    assert raw_res.json()["writable"] is True

    # Invalid cron should fail validation with 422 and leave file untouched
    bad_yaml = original_yaml.replace('cron: "0 9 1 * *"', 'cron: "bad cron"')
    bad_res = client.put("/api/config/raw", json={"yaml_text": bad_yaml})
    assert bad_res.status_code == 422
    assert 'cron: "0 9 1 * *"' in cfg_path.read_text(encoding="utf-8")

    # Valid update should save and reload live status
    good_yaml = original_yaml.replace('cron: "0 9 1 * *"', 'cron: "30 8 1 * *"')
    good_res = client.put("/api/config/raw", json={"yaml_text": good_yaml})
    assert good_res.status_code == 200
    assert good_res.json()["saved"] is True

    status = client.get("/api/status").json()
    assert status["cron"] == "30 8 1 * *"


def test_web_empty_printer_and_structured_config_update(tmp_path: Path) -> None:
    archive_dir = tmp_path / "output"
    cfg_path = tmp_path / "config.yaml"
    config = AppConfig(page=PageConfig(archive_dir=str(archive_dir)))
    app = create_app(
        config=config,
        config_path=cfg_path,
        history=JobHistoryStore(archive_dir / "history.db"),
        start_scheduler=False,
    )
    client = TestClient(app)

    # Default printer is empty; live print should return 400 with clear guidance
    status = client.get("/api/status").json()
    assert status["printer_configured"] is False

    check = client.get("/api/printer/check").json()
    assert check["configured"] is False
    assert check["reachable"] is False

    blocked = client.post("/api/jobs/run", json={"month": "2027-01", "dry_run": False})
    assert blocked.status_code == 400

    # Configure printer, schedule, and calendar via structured PUT /api/config
    sample_ics = Path(__file__).resolve().parents[1] / "examples" / "sample.ics"
    form_res = client.get("/api/config").json()
    payload = form_res["config"]
    payload["printer"]["uri"] = "ipp://192.168.1.88:631/ipp/print"
    payload["printer"]["name"] = "Living Room Canon"
    payload["schedule"]["cron"] = "15 10 5 * *"
    payload["calendars"] = [
        {
            "name": "Home",
            "type": "ics",
            "path": str(sample_ics),
            "color": "#0095D9",
            "highlight": True,
            "include_in_recap": True,
        }
    ]
    save_res = client.put("/api/config", json=payload)
    assert save_res.status_code == 200
    assert save_res.json()["saved"] is True
    assert cfg_path.exists()

    updated = client.get("/api/status").json()
    assert updated["printer_configured"] is True
    assert updated["cron"] == "15 10 5 * *"
    assert updated["config"]["printer"]["name"] == "Living Room Canon"
    assert len(updated["config"]["calendars"]) == 1
