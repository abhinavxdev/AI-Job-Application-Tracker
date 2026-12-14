"""Atomic Excel workbook regeneration from authoritative SQLite data."""

from __future__ import annotations

import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

if TYPE_CHECKING:
    from database.repository import JobTrackerRepository


_HEADER_FILL = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
_HEADER_FONT = Font(color="FFFFFF", bold=True)


def _format_timestamp(iso_str: str | None, tz: ZoneInfo) -> str:
    if not iso_str:
        return ""
    try:
        dt = datetime.fromisoformat(iso_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M %Z")
    except ValueError:
        return iso_str


def _style_sheet(ws, column_widths: list[int]) -> None:
    ws.freeze_panes = "A2"
    if ws.max_row >= 1 and ws.max_column >= 1:
        ws.auto_filter.ref = f"A1:{get_column_letter(ws.max_column)}{ws.max_row}"
    for col_idx, cell in enumerate(ws[1], start=1):
        cell.fill = _HEADER_FILL
        cell.font = _HEADER_FONT
        cell.alignment = Alignment(vertical="center")
        if col_idx <= len(column_widths):
            ws.column_dimensions[get_column_letter(col_idx)].width = column_widths[col_idx - 1]


def export_applications_to_excel(
    repo: JobTrackerRepository,
    excel_path: Path,
    timezone_name: str = "UTC",
) -> Path:
    """Regenerate the Excel workbook atomically using a temp file and os.replace."""
    tz = ZoneInfo(timezone_name)
    applications = repo.list_applications()
    history = repo.list_status_history()
    summary = repo.get_summary_counts()

    wb = Workbook()

    # Sheet 1: Applications
    ws_apps = wb.active
    ws_apps.title = "Applications"
    ws_apps.append([
        "ID",
        "Company",
        "Role",
        "Status",
        "Applied At",
        "Last Updated",
        "Location",
        "Source",
        "Job URL",
        "Notes",
    ])
    for app in applications:
        ws_apps.append([
            app["id"],
            app["company"],
            app["role"],
            app["status"],
            _format_timestamp(app["applied_at"], tz),
            _format_timestamp(app["last_updated_at"], tz),
            app["location"] or "",
            app["source"],
            app["job_url"] or "",
            app["notes"] or "",
        ])
    _style_sheet(ws_apps, [8, 24, 30, 14, 22, 22, 18, 10, 36, 40])

    # Sheet 2: Status History
    ws_hist = wb.create_sheet(title="Status History")
    ws_hist.append([
        "ID",
        "Application ID",
        "Company",
        "Role",
        "Previous Status",
        "New Status",
        "Changed At",
        "Source",
        "Note",
    ])
    for item in history:
        ws_hist.append([
            item["id"],
            item["application_id"],
            item["company"],
            item["role"],
            item["previous_status"] or "",
            item["new_status"],
            _format_timestamp(item["changed_at"], tz),
            item["source"],
            item["note"] or "",
        ])
    _style_sheet(ws_hist, [8, 14, 24, 28, 16, 16, 22, 10, 40])

    # Sheet 3: Summary
    ws_summary = wb.create_sheet(title="Summary")
    ws_summary.append(["Metric", "Count"])
    for key, value in summary.items():
        ws_summary.append([key, value])
    _style_sheet(ws_summary, [22, 12])

    excel_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{excel_path.stem}_",
        suffix=".tmp.xlsx",
        dir=str(excel_path.parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        wb.save(str(tmp_path))
        wb.close()
        os.replace(str(tmp_path), str(excel_path))
        return excel_path
    except Exception:
        wb.close()
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
