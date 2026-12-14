"""Integration tests for worker pipeline and secret-safe log redaction."""

from __future__ import annotations

import logging
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from config.settings import Settings
from database.repository import JobTrackerRepository
from services.groq_service import (
    ExternalProcessingDisabledError,
    ExtractionError,
    GroqExtractor,
)
from services.models import ApplicationStatus, EmailMessage, ExtractedJobEvent
from services.worker import JobTrackerWorker
from utils.logging_setup import SecretRedactingFilter


class _FakeGmailService:
    def __init__(self, messages: list[EmailMessage]) -> None:
        self._messages = messages

    def fetch_candidate_messages(
        self, after_epoch_seconds: int, max_results: int = 100
    ) -> list[EmailMessage]:
        return [
            m for m in self._messages
            if (m.internal_date_ms // 1000) >= after_epoch_seconds
        ][:max_results]


class _FakeGroqExtractor(GroqExtractor):
    def __init__(self, responses: dict[str, ExtractedJobEvent | Exception]) -> None:
        super().__init__(api_key=None, model="fake", enable_external_llm=True)
        self._responses = responses

    def extract(self, sanitized_text: str) -> ExtractedJobEvent:
        for needle, result in self._responses.items():
            if needle in sanitized_text:
                if isinstance(result, Exception):
                    raise result
                return result
        return ExtractedJobEvent(is_job_related=False, confidence=0.9)


class WorkerIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        root = Path(self.tmpdir.name)
        self.settings = Settings(
            _env_file=None,
            database_path=root / "tracker.sqlite3",
            excel_path=root / "applications.xlsx",
            log_path=root / "tracker.log",
            enable_external_llm=True,
        )
        self.repo = JobTrackerRepository(self.settings.database_path)

    def test_end_to_end_sync_with_privacy_block_and_retryable_failure(self) -> None:
        t1 = datetime(2026, 5, 1, 9, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 5, 1, 10, 0, tzinfo=timezone.utc)
        t3 = datetime(2026, 5, 1, 11, 0, tzinfo=timezone.utc)

        messages = [
            EmailMessage(
                message_id="m-otp",
                thread_id="t-otp",
                sender="security@workday.com",
                subject="Your verification code",
                received_at=t1,
                internal_date_ms=int(t1.timestamp() * 1000),
                body_text="Your OTP is 998877",
            ),
            EmailMessage(
                message_id="m-job-1",
                thread_id="t-job-1",
                sender="talent@acme.com",
                subject="Thank you for applying to Acme",
                received_at=t2,
                internal_date_ms=int(t2.timestamp() * 1000),
                body_text="Thank you for applying to Backend Engineer at Acme.",
            ),
            EmailMessage(
                message_id="m-job-fail",
                thread_id="t-job-2",
                sender="recruiting@beta.io",
                subject="Interview with Beta",
                received_at=t3,
                internal_date_ms=int(t3.timestamp() * 1000),
                body_text="We would like to invite you to an interview at Beta.",
            ),
        ]

        gmail = _FakeGmailService(messages)
        extractor = _FakeGroqExtractor({
            "Acme": ExtractedJobEvent(
                is_job_related=True,
                confidence=0.95,
                company="Acme",
                role="Backend Engineer",
                status=ApplicationStatus.APPLIED,
            ),
            "Beta": ExtractionError("transient 503"),
        })
        worker = JobTrackerWorker(
            settings=self.settings,
            repository=self.repo,
            gmail_service=gmail,
            extractor=extractor,
        )

        summary1 = worker.run_once()
        self.assertEqual(summary1.fetched_count, 3)
        self.assertEqual(summary1.blocked_privacy_count, 1)
        self.assertEqual(summary1.processed_count, 1)
        self.assertEqual(summary1.failed_count, 1)
        self.assertTrue(summary1.excel_updated)
        self.assertTrue(self.settings.excel_path.exists())

        # Second run fixes Beta extraction -> skipped_existing=2, processed=1
        extractor._responses["Beta"] = ExtractedJobEvent(
            is_job_related=True,
            confidence=0.93,
            company="Beta",
            role="Software Engineer",
            status=ApplicationStatus.INTERVIEW,
        )
        summary2 = worker.run_once()
        self.assertEqual(summary2.skipped_existing_count, 2)
        self.assertEqual(summary2.processed_count, 1)
        self.assertEqual(summary2.failed_count, 0)
        self.assertEqual(len(self.repo.list_applications()), 2)

    def test_requires_explicit_external_llm_opt_in(self) -> None:
        disabled_settings = Settings(
            _env_file=None,
            database_path=self.settings.database_path,
            excel_path=self.settings.excel_path,
            log_path=self.settings.log_path,
            enable_external_llm=False,
        )
        t = datetime(2026, 5, 1, 9, 0, tzinfo=timezone.utc)
        gmail = _FakeGmailService([
            EmailMessage(
                message_id="m-opt",
                thread_id="t-opt",
                sender="jobs@greenhouse.io",
                subject="Thank you for applying",
                received_at=t,
                internal_date_ms=int(t.timestamp() * 1000),
                body_text="Thank you for applying to Example Co.",
            )
        ])
        worker = JobTrackerWorker(
            settings=disabled_settings,
            repository=self.repo,
            gmail_service=gmail,
        )
        with self.assertRaises(ExternalProcessingDisabledError):
            worker.run_once()

    def test_privacy_only_mode_does_not_mutate_emails_or_cursor(self) -> None:
        t = datetime(2026, 5, 1, 9, 0, tzinfo=timezone.utc)
        gmail = _FakeGmailService([
            EmailMessage(
                message_id="m-otp-dry",
                thread_id="t-otp-dry",
                sender="security@workday.com",
                subject="Your verification code",
                received_at=t,
                internal_date_ms=int(t.timestamp() * 1000),
                body_text="Your OTP is 112233",
            ),
            EmailMessage(
                message_id="m-job-dry",
                thread_id="t-job-dry",
                sender="jobs@greenhouse.io",
                subject="Thank you for applying",
                received_at=t,
                internal_date_ms=int(t.timestamp() * 1000),
                body_text="Thank you for applying to Example Co.",
            ),
        ])
        worker = JobTrackerWorker(
            settings=self.settings,
            repository=self.repo,
            gmail_service=gmail,
        )
        summary = worker.run_once(privacy_only=True)
        self.assertEqual(summary.mode, "privacy_only")
        self.assertEqual(summary.blocked_privacy_count, 1)
        self.assertEqual(self.repo.list_recent_emails(), [])
        self.assertIsNone(self.repo.get_sync_cursor_ms())

    def test_secret_redacting_filter(self) -> None:
        filt = SecretRedactingFilter(secret_values=["my-super-secret-groq-key"])
        record = logging.LogRecord(
            name="job_tracker",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="Using key my-super-secret-groq-key and Bearer ya29.abc1234567890",
            args=(),
            exc_info=None,
        )
        filt.filter(record)
        self.assertNotIn("my-super-secret-groq-key", record.msg)
        self.assertNotIn("ya29.abc1234567890", record.msg)
        self.assertIn("[REDACTED]", record.msg)

    def test_module_imports_have_no_circular_dependencies(self) -> None:
        import dashboard.app  # noqa: F401
        import main  # noqa: F401
        from database.repository import JobTrackerRepository  # noqa: F401
        from services.excel_service import export_applications_to_excel  # noqa: F401

    def test_dashboard_metrics_and_sync_cursor_helpers(self) -> None:
        from dashboard.app import compute_funnel_metrics, format_sync_cursor

        metrics = compute_funnel_metrics({
            "Total": 10,
            "Applied": 4,
            "Assessment": 2,
            "Interview": 2,
            "Offer": 1,
            "Rejected": 1,
            "Withdrawn": 0,
        })
        self.assertEqual(metrics["active_pipeline"], 8)
        self.assertAlmostEqual(metrics["response_rate"], 60.0)
        self.assertAlmostEqual(metrics["interview_rate"], 30.0)
        self.assertAlmostEqual(metrics["offer_rate"], 10.0)

        self.assertEqual(format_sync_cursor(None, "Asia/Kolkata"), "Never synced")
        self.assertIn("2026-05-01", format_sync_cursor(1777636800000, "UTC"))


if __name__ == "__main__":
    unittest.main()
