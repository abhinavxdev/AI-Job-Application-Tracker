"""Tests for transactional SQLite repository, matching, and review queue."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from database.repository import JobTrackerRepository
from services.models import (
    ApplicationStatus,
    EmailMessage,
    ExtractedJobEvent,
    PrivacyGateResult,
)


def _msg(
    msg_id: str,
    thread_id: str,
    day: int,
    subject: str = "Application update",
) -> EmailMessage:
    dt = datetime(2026, 5, day, 10, 0, tzinfo=timezone.utc)
    return EmailMessage(
        message_id=msg_id,
        thread_id=thread_id,
        sender="jobs@acme.com",
        subject=subject,
        received_at=dt,
        internal_date_ms=int(dt.timestamp() * 1000),
        snippet=subject,
        body_text=subject,
    )


class DatabaseRepositoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.db_path = Path(self.tmpdir.name) / "tracker.sqlite3"
        self.repo = JobTrackerRepository(self.db_path)
        self.repo.init_schema()
        self.gate_ok = PrivacyGateResult(allowed=True, reason="matched_job_signals")

    def test_ingest_progression_and_out_of_order_protection(self) -> None:
        # Newer Interview arrives first
        interview = ExtractedJobEvent(
            is_job_related=True,
            confidence=0.95,
            company="Acme Inc.",
            role="Backend Engineer",
            status=ApplicationStatus.INTERVIEW,
            summary="Invited to technical interview.",
        )
        outcome1 = self.repo.ingest_extracted_event(
            _msg("m2", "t1", day=10), self.gate_ok, interview
        )
        self.assertEqual(outcome1, "processed")

        # Older Applied confirmation arrives out-of-order on same thread
        applied = ExtractedJobEvent(
            is_job_related=True,
            confidence=0.95,
            company="Acme",
            role="Backend Engineer",
            status=ApplicationStatus.APPLIED,
            summary="Application received.",
        )
        outcome2 = self.repo.ingest_extracted_event(
            _msg("m1", "t1", day=2), self.gate_ok, applied
        )
        self.assertEqual(outcome2, "processed")

        apps = self.repo.list_applications()
        self.assertEqual(len(apps), 1)
        # Status must NOT regress to Applied; applied_at backfills to day 2.
        self.assertEqual(apps[0]["status"], "Interview")
        self.assertTrue(apps[0]["applied_at"].startswith("2026-05-02"))

    def test_ambiguous_company_match_queues_for_review_and_resolves(self) -> None:
        ev1 = ExtractedJobEvent(
            is_job_related=True,
            confidence=0.9,
            company="Globex Corp",
            role="Platform Engineer",
            status=ApplicationStatus.APPLIED,
        )
        self.repo.ingest_extracted_event(_msg("g1", "thr-a", day=1), self.gate_ok, ev1)

        # Different role on a different thread at the same company -> queued for review
        ev2 = ExtractedJobEvent(
            is_job_related=True,
            confidence=0.9,
            company="Globex",
            role="Site Reliability Engineer",
            status=ApplicationStatus.INTERVIEW,
        )
        outcome = self.repo.ingest_extracted_event(
            _msg("g2", "thr-b", day=3), self.gate_ok, ev2
        )
        self.assertEqual(outcome, "review_needed")

        reviews = self.repo.list_pending_reviews()
        self.assertEqual(len(reviews), 1)

        created_id = self.repo.resolve_review_item(
            review_id=reviews[0]["id"],
            action="create_new",
            company="Globex",
            role="Site Reliability Engineer",
            status="Interview",
        )
        self.assertIsNotNone(created_id)
        self.assertEqual(len(self.repo.list_pending_reviews()), 0)
        self.assertEqual(len(self.repo.list_applications()), 2)

    def test_failed_email_remains_retryable(self) -> None:
        m = _msg("fail-1", "thr-f", day=5)
        self.repo.record_failed_email(m, "temporary timeout")
        self.assertFalse(self.repo.is_message_already_handled("fail-1"))

        ev = ExtractedJobEvent(
            is_job_related=True,
            confidence=0.92,
            company="Initech",
            role="Data Engineer",
            status=ApplicationStatus.APPLIED,
        )
        outcome = self.repo.ingest_extracted_event(m, self.gate_ok, ev)
        self.assertEqual(outcome, "processed")
        self.assertTrue(self.repo.is_message_already_handled("fail-1"))

    def test_manual_entry_and_update_records_history(self) -> None:
        app_id = self.repo.create_manual_application(
            company="Stark Industries",
            role="ML Engineer",
            status="Applied",
            notes="Applied via referral",
        )
        self.repo.update_application(
            application_id=app_id,
            company="Stark Industries",
            role="ML Engineer",
            status="Offer",
            location="Remote",
        )
        history = self.repo.list_status_history(app_id)
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0]["new_status"], "Offer")
        self.assertEqual(history[0]["previous_status"], "Applied")

    def test_delete_application_and_email_summary_counts(self) -> None:
        app_id = self.repo.create_manual_application(
            company="Wayne Enterprises",
            role="Security Engineer",
            status="Applied",
        )
        self.repo.delete_application(app_id)
        self.assertEqual(self.repo.list_applications(), [])
        self.assertEqual(self.repo.list_status_history(app_id), [])
        with self.assertRaises(ValueError):
            self.repo.delete_application(app_id)

        self.repo.record_failed_email(_msg("e-fail", "t-fail", day=6), "timeout")
        blocked_gate = PrivacyGateResult(
            allowed=False, reason="blocked_sensitive_content", blocked_signals=["otp"]
        )
        self.repo.record_privacy_blocked_email(_msg("e-blk", "t-blk", day=6), blocked_gate)
        email_counts = self.repo.get_email_summary_counts()
        self.assertEqual(email_counts["total"], 2)
        self.assertEqual(email_counts["failed"], 1)
        self.assertEqual(email_counts["ignored"], 1)
        self.assertEqual(email_counts["privacy_blocked"], 1)


if __name__ == "__main__":
    unittest.main()
