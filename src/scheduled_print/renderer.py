"""HTML, PDF, PWG Raster, and JPEG rendering for the monthly digest page."""

from __future__ import annotations

import math
import subprocess
import tempfile
from pathlib import Path
from typing import Literal

from jinja2 import Environment, PackageLoader, select_autoescape

from scheduled_print.config import PageConfig
from scheduled_print.models import CalendarEvent, MonthDigest

CMYK_SWATCHES = [
    {"label": "C", "full": "#00AEEF", "mid": "#66CEF5", "light": "#CCEFFC"},
    {"label": "M", "full": "#EC008C", "mid": "#F466BA", "light": "#FBCDE8"},
    {"label": "Y", "full": "#FFF200", "mid": "#FFF766", "light": "#FFFCCC"},
    {"label": "R", "full": "#ED1C24", "mid": "#F4777C", "light": "#FBD2D3"},
    {"label": "G", "full": "#00A651", "mid": "#66CA97", "light": "#CCEDDC"},
    {"label": "B", "full": "#2E3192", "mid": "#8283BE", "light": "#D5D6E9"},
    {"label": "K", "full": "#000000", "mid": "#666666", "light": "#CCCCCC"},
]

PAPER_POINTS: dict[str, tuple[int, int]] = {
    "letter": (612, 792),  # 8.5 x 11 in
    "a4": (595, 842),      # 210 x 297 mm
}


def tint_hex(hex_color: str, strength: float = 0.15) -> str:
    """Blend a #RRGGBB color toward pure white for crisp, print-safe soft backgrounds."""
    cleaned = hex_color.lstrip("#")
    if len(cleaned) != 6:
        return "#F3F4F6"
    r = int(cleaned[0:2], 16)
    g = int(cleaned[2:4], 16)
    b = int(cleaned[4:6], 16)
    tr = round(255 + (r - 255) * strength)
    tg = round(255 + (g - 255) * strength)
    tb = round(255 + (b - 255) * strength)
    return f"#{tr:02X}{tg:02X}{tb:02X}"


def _chunk_highlights(events: list[CalendarEvent], cols: int = 3) -> list[list[CalendarEvent | None]]:
    """Arrange highlights into fixed-width table rows, padding the final row with None."""
    rows: list[list[CalendarEvent | None]] = []
    for i in range(0, len(events), cols):
        chunk: list[CalendarEvent | None] = list(events[i : i + cols])
        while len(chunk) < cols:
            chunk.append(None)
        rows.append(chunk)
    return rows


def _split_columns(events: list[CalendarEvent], num_cols: int) -> list[list[CalendarEvent]]:
    """Split recap events evenly across columns top-to-bottom."""
    if not events:
        return []
    per_col = math.ceil(len(events) / num_cols)
    return [events[i : i + per_col] for i in range(0, len(events), per_col)]


def _build_jinja_env() -> Environment:
    env = Environment(
        loader=PackageLoader("scheduled_print", "templates"),
        autoescape=select_autoescape(["html", "xml"]),
    )
    env.filters["tint"] = tint_hex
    return env


def render_html(digest: MonthDigest, page: PageConfig) -> str:
    """Render the monthly digest to a self-contained HTML string."""
    env = _build_jinja_env()
    template = env.get_template("monthly_page.html")

    num_weeks = max(len(digest.weeks), 5)
    # Keep total page height comfortably inside 1 single sheet even for 6-week months.
    if page.paper_size == "a4":
        cell_height_pt = 64 if num_weeks <= 5 else 54
        page_css_size = "A4 portrait"
    else:
        cell_height_pt = 56 if num_weeks <= 5 else 47
        page_css_size = "letter portrait"

    # Use 3 columns for denser recaps so everything stays compact on a single page.
    recap_cols_count = 3 if len(digest.recap_events) > 10 else 2
    recap_columns = _split_columns(digest.recap_events, recap_cols_count)
    recap_col_width_pct = round(100 / max(len(recap_columns), 1), 2)

    return template.render(
        digest=digest,
        page=page,
        page_css_size=page_css_size,
        cell_height_pt=cell_height_pt,
        highlight_rows=_chunk_highlights(digest.highlights, cols=3),
        recap_columns=recap_columns,
        recap_col_width_pct=recap_col_width_pct,
        cmyk_swatches=CMYK_SWATCHES,
    )


def render_pdf(html: str) -> bytes:
    """Compile HTML to a print-ready PDF byte payload using WeasyPrint."""
    from weasyprint import HTML  # Imported lazily so non-PDF tests run without system libs

    pdf_bytes = HTML(string=html).write_pdf()
    if not pdf_bytes:
        raise RuntimeError("WeasyPrint produced an empty PDF document.")
    return pdf_bytes


def convert_pdf_to_pwg_raster(
    pdf_bytes: bytes,
    paper_size: Literal["letter", "a4"] = "letter",
    dpi: int = 300,
) -> bytes:
    """Convert PDF bytes to 8-bit sRGB PWG Raster (image/pwg-raster) via Ghostscript."""
    width_pt, height_pt = PAPER_POINTS[paper_size]
    with tempfile.TemporaryDirectory(prefix="sp-pwg-") as tmpdir:
        in_pdf = Path(tmpdir) / "page.pdf"
        out_pwg = Path(tmpdir) / "page.pwg"
        in_pdf.write_bytes(pdf_bytes)

        cmd = [
            "gs",
            "-dNOPAUSE",
            "-dBATCH",
            "-dSAFER",
            "-sDEVICE=pwgraster",
            f"-sOutputFile={out_pwg}",
            f"-r{dpi}",
            f"-dDEVICEWIDTHPOINTS={width_pt}",
            f"-dDEVICEHEIGHTPOINTS={height_pt}",
            "-dcupsBitsPerColor=8",
            "-dcupsColorSpace=19",  # sRGB (IPP Everywhere standard)
            str(in_pdf),
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if result.returncode != 0 or not out_pwg.exists():
            raise RuntimeError(
                f"Ghostscript PWG Raster conversion failed (exit {result.returncode}): "
                f"{result.stderr.strip() or result.stdout.strip()}"
            )
        return out_pwg.read_bytes()


def convert_pdf_to_jpeg(pdf_bytes: bytes, dpi: int = 300) -> bytes:
    """Convert the first page of a PDF to a 300 DPI JPEG via poppler's pdftoppm."""
    with tempfile.TemporaryDirectory(prefix="sp-jpg-") as tmpdir:
        in_pdf = Path(tmpdir) / "page.pdf"
        out_prefix = Path(tmpdir) / "page"
        in_pdf.write_bytes(pdf_bytes)

        cmd = [
            "pdftoppm",
            "-jpeg",
            "-r",
            str(dpi),
            "-f",
            "1",
            "-l",
            "1",
            "-singlefile",
            str(in_pdf),
            str(out_prefix),
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, check=False)
        out_jpg = Path(f"{out_prefix}.jpg")
        if result.returncode != 0 or not out_jpg.exists():
            raise RuntimeError(
                f"pdftoppm JPEG conversion failed (exit {result.returncode}): "
                f"{result.stderr.strip() or result.stdout.strip()}"
            )
        return out_jpg.read_bytes()
