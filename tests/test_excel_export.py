"""Tests for atomic Excel workbook generation from SQLite."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openpyxl import load_workbook

from database.repository import JobTrackerRepository
from services.excel_service import export_applications_to_excel


class ExcelExportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        self.repo = JobTrackerRepository(self.root / "tracker.sqlite3")
        self.repo.init_schema()
        self.excel_path = self.root / "job_applications.xlsx"

    def test_export_creates_multi_sheet_workbook(self) -> None:
        self.repo.create_manual_application(
            company="Acme Corp",
            role="Software Engineer",
            status="Applied",
            location="Bengaluru",
        )
        out = export_applications_to_excel(
            repo=self.repo,
            excel_path=self.excel_path,
            timezone_name="Asia/Kolkata",
        )
        self.assertTrue(out.exists())

        wb = load_workbook(out)
        self.assertEqual(wb.sheetnames, ["Applications", "Status History", "Summary"])
        ws_apps = wb["Applications"]
        self.assertEqual(ws_apps.cell(row=2, column=2).value, "Acme Corp")
        self.assertEqual(ws_apps.cell(row=2, column=3).value, "Software Engineer")
        self.assertEqual(ws_apps.cell(row=2, column=4).value, "Applied")
        wb.close()

    def test_atomic_replace_preserves_existing_file_on_error(self) -> None:
        self.repo.create_manual_application(company="First Co", role="Dev", status="Applied")
        export_applications_to_excel(self.repo, self.excel_path, "UTC")
        original_bytes = self.excel_path.read_bytes()

        with patch("services.excel_service.os.replace", side_effect=OSError("disk error")):
            with self.assertRaises(OSError):
                export_applications_to_excel(self.repo, self.excel_path, "UTC")

        self.assertEqual(self.excel_path.read_bytes(), original_bytes)
        leftovers = [p for p in self.root.iterdir() if p.name.endswith(".tmp.xlsx")]
        self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main()
