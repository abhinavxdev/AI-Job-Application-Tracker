"""Transactional SQLite repository for applications, emails, history, and reviews."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from database.schema import get_connection, initialize_database
from services.models import (
    ApplicationStatus,
    EmailMessage,
    ExtractedJobEvent,
    PrivacyGateResult,
    should_advance_status,
)
from utils.text import normalize_company, normalize_role


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _to_utc_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat()
    return dt.astimezone(timezone.utc).isoformat()


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class JobTrackerRepository:
    """Encapsulates all SQLite persistence with explicit transaction boundaries."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    def init_schema(self) -> None:
        initialize_database(self.db_path)

    def _connect(self) -> sqlite3.Connection:
        return get_connection(self.db_path)

    # ------------------------------------------------------------------
    # Sync cursor & idempotency checks
    # ------------------------------------------------------------------
    def get_sync_cursor_ms(self) -> int | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT value FROM sync_state WHERE key = 'last_internal_date_ms'"
            ).fetchone()
            return int(row["value"]) if row else None
        finally:
            conn.close()

    def update_sync_cursor_ms(self, internal_date_ms: int) -> None:
        now_iso = _utc_now_iso()
        conn = self._connect()
        try:
            with conn:
                existing = conn.execute(
                    "SELECT value FROM sync_state WHERE key = 'last_internal_date_ms'"
                ).fetchone()
                if existing and int(existing["value"]) >= internal_date_ms:
                    return
                conn.execute(
                    """
                    INSERT INTO sync_state (key, value, updated_at)
                    VALUES ('last_internal_date_ms', ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = excluded.updated_at
                    """,
                    (str(internal_date_ms), now_iso),
                )
        finally:
            conn.close()

    def is_message_already_handled(self, gmail_message_id: str) -> bool:
        """Return True unless the message has never been seen or previously failed."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT processing_state FROM emails WHERE gmail_message_id = ?",
                (gmail_message_id,),
            ).fetchone()
            if row is None:
                return False
            return row["processing_state"] != "failed"
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Email ingestion (privacy gate, failures, extracted job events)
    # ------------------------------------------------------------------
    def record_privacy_blocked_email(
        self,
        message: EmailMessage,
        gate_result: PrivacyGateResult,
    ) -> None:
        """Persist a locally blocked email as ignored without calling Groq."""
        now_iso = _utc_now_iso()
        conn = self._connect()
        try:
            with conn:
                self._upsert_email_record(
                    conn=conn,
                    message=message,
                    application_id=None,
                    privacy_decision="blocked",
                    privacy_reason=gate_result.reason,
                    classification="non_job",
                    extracted_status=None,
                    confidence=None,
                    processing_state="ignored",
                    error_message=None,
                    raw_payload_json=json.dumps({
                        "blocked_signals": gate_result.blocked_signals,
                        "reason": gate_result.reason,
                    }),
                    processed_at=now_iso,
                )
        finally:
            conn.close()

    def record_failed_email(
        self,
        message: EmailMessage,
        error_message: str,
        privacy_decision: str = "passed",
        privacy_reason: str = "matched_job_signals",
    ) -> None:
        """Record a retryable failure for a message without advancing its state."""
        now_iso = _utc_now_iso()
        conn = self._connect()
        try:
            with conn:
                self._upsert_email_record(
                    conn=conn,
                    message=message,
                    application_id=None,
                    privacy_decision=privacy_decision,
                    privacy_reason=privacy_reason,
                    classification="failed",
                    extracted_status=None,
                    confidence=None,
                    processing_state="failed",
                    error_message=error_message[:500],
                    raw_payload_json=None,
                    processed_at=now_iso,
                )
        finally:
            conn.close()

    def ingest_extracted_event(
        self,
        message: EmailMessage,
        gate_result: PrivacyGateResult,
        event: ExtractedJobEvent,
        confidence_threshold: float = 0.7,
    ) -> str:
        """Atomically persist a Groq-extracted event, application, and status history.

        Returns one of: 'ignored', 'processed', 'review_needed'.
        """
        now_iso = _utc_now_iso()
        received_iso = _to_utc_iso(message.received_at)
        payload_json = event.model_dump_json()

        conn = self._connect()
        try:
            with conn:
                if not event.is_job_related:
                    self._upsert_email_record(
                        conn=conn,
                        message=message,
                        application_id=None,
                        privacy_decision="passed",
                        privacy_reason=gate_result.reason,
                        classification="non_job",
                        extracted_status=None,
                        confidence=event.confidence,
                        processing_state="ignored",
                        error_message=None,
                        raw_payload_json=payload_json,
                        processed_at=now_iso,
                    )
                    return "ignored"

                if (
                    event.confidence < confidence_threshold
                    or not event.company
                    or event.status is None
                ):
                    candidate_ids = self._find_company_candidate_ids(conn, event.company)
                    email_id = self._upsert_email_record(
                        conn=conn,
                        message=message,
                        application_id=None,
                        privacy_decision="passed",
                        privacy_reason=gate_result.reason,
                        classification="ambiguous",
                        extracted_status=event.status.value if event.status else None,
                        confidence=event.confidence,
                        processing_state="review_needed",
                        error_message=None,
                        raw_payload_json=payload_json,
                        processed_at=now_iso,
                    )
                    self._upsert_review_item(
                        conn=conn,
                        email_id=email_id,
                        candidate_ids=candidate_ids,
                        proposed_company=event.company,
                        proposed_role=event.role,
                        proposed_status=event.status.value if event.status else None,
                        reason="low_confidence_or_missing_fields",
                        created_at=now_iso,
                    )
                    return "review_needed"

                matched_app, ambiguous_ids = self._match_application(
                    conn=conn,
                    thread_id=message.thread_id,
                    company=event.company,
                    role=event.role,
                )

                if ambiguous_ids:
                    email_id = self._upsert_email_record(
                        conn=conn,
                        message=message,
                        application_id=None,
                        privacy_decision="passed",
                        privacy_reason=gate_result.reason,
                        classification="ambiguous",
                        extracted_status=event.status.value,
                        confidence=event.confidence,
                        processing_state="review_needed",
                        error_message=None,
                        raw_payload_json=payload_json,
                        processed_at=now_iso,
                    )
                    self._upsert_review_item(
                        conn=conn,
                        email_id=email_id,
                        candidate_ids=ambiguous_ids,
                        proposed_company=event.company,
                        proposed_role=event.role,
                        proposed_status=event.status.value,
                        reason="ambiguous_application_match",
                        created_at=now_iso,
                    )
                    return "review_needed"

                if matched_app is None:
                    app_id = self._insert_application(
                        conn=conn,
                        company=event.company,
                        role=event.role or "Unspecified Role",
                        status=event.status.value,
                        source="gmail",
                        applied_at=received_iso,
                        last_updated_at=received_iso,
                        location=event.location,
                        job_url=event.job_url,
                        notes=event.summary,
                        now_iso=now_iso,
                    )
                    email_id = self._upsert_email_record(
                        conn=conn,
                        message=message,
                        application_id=app_id,
                        privacy_decision="passed",
                        privacy_reason=gate_result.reason,
                        classification="job_application",
                        extracted_status=event.status.value,
                        confidence=event.confidence,
                        processing_state="processed",
                        error_message=None,
                        raw_payload_json=payload_json,
                        processed_at=now_iso,
                    )
                    self._insert_status_history(
                        conn=conn,
                        application_id=app_id,
                        email_id=email_id,
                        previous_status=None,
                        new_status=event.status.value,
                        changed_at=received_iso,
                        source="gmail",
                        note=event.summary,
                        created_at=now_iso,
                    )
                    return "processed"

                # Existing application matched conservatively.
                app_id = int(matched_app["id"])
                email_id = self._upsert_email_record(
                    conn=conn,
                    message=message,
                    application_id=app_id,
                    privacy_decision="passed",
                    privacy_reason=gate_result.reason,
                    classification="job_application",
                    extracted_status=event.status.value,
                    confidence=event.confidence,
                    processing_state="processed",
                    error_message=None,
                    raw_payload_json=payload_json,
                    processed_at=now_iso,
                )
                self._apply_event_to_existing_application(
                    conn=conn,
                    app_row=matched_app,
                    email_id=email_id,
                    event=event,
                    received_at=message.received_at,
                    now_iso=now_iso,
                )
                return "processed"
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Manual entry, editing, and review queue resolution (Dashboard)
    # ------------------------------------------------------------------
    def create_manual_application(
        self,
        company: str,
        role: str,
        status: str = ApplicationStatus.APPLIED.value,
        applied_at: datetime | None = None,
        location: str | None = None,
        job_url: str | None = None,
        notes: str | None = None,
    ) -> int:
        """Create a manual job application and initial status history transactionally."""
        company_clean = company.strip()
        role_clean = role.strip()
        if not company_clean or not role_clean:
            raise ValueError("Company and role are required.")
        ApplicationStatus(status)

        now_iso = _utc_now_iso()
        applied_iso = _to_utc_iso(applied_at) if applied_at else now_iso

        conn = self._connect()
        try:
            with conn:
                app_id = self._insert_application(
                    conn=conn,
                    company=company_clean,
                    role=role_clean,
                    status=status,
                    source="manual",
                    applied_at=applied_iso,
                    last_updated_at=applied_iso,
                    location=location.strip() if location and location.strip() else None,
                    job_url=job_url.strip() if job_url and job_url.strip() else None,
                    notes=notes.strip() if notes and notes.strip() else None,
                    now_iso=now_iso,
                )
                self._insert_status_history(
                    conn=conn,
                    application_id=app_id,
                    email_id=None,
                    previous_status=None,
                    new_status=status,
                    changed_at=applied_iso,
                    source="manual",
                    note="Manual entry created",
                    created_at=now_iso,
                )
                return app_id
        finally:
            conn.close()

    def update_application(
        self,
        application_id: int,
        company: str,
        role: str,
        status: str,
        location: str | None = None,
        job_url: str | None = None,
        notes: str | None = None,
    ) -> None:
        """Update an existing application from the dashboard and record status changes."""
        ApplicationStatus(status)
        company_clean = company.strip()
        role_clean = role.strip()
        if not company_clean or not role_clean:
            raise ValueError("Company and role are required.")

        now_iso = _utc_now_iso()
        conn = self._connect()
        try:
            with conn:
                row = conn.execute(
                    "SELECT * FROM applications WHERE id = ?",
                    (application_id,),
                ).fetchone()
                if row is None:
                    raise ValueError(f"Application {application_id} not found.")

                prev_status = row["status"]
                conn.execute(
                    """
                    UPDATE applications
                    SET company = ?,
                        company_normalized = ?,
                        role = ?,
                        role_normalized = ?,
                        status = ?,
                        location = ?,
                        job_url = ?,
                        notes = ?,
                        needs_review = 0,
                        last_updated_at = CASE WHEN ? != ? THEN ? ELSE last_updated_at END,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        company_clean,
                        normalize_company(company_clean),
                        role_clean,
                        normalize_role(role_clean),
                        status,
                        location.strip() if location and location.strip() else None,
                        job_url.strip() if job_url and job_url.strip() else None,
                        notes.strip() if notes and notes.strip() else None,
                        prev_status,
                        status,
                        now_iso,
                        now_iso,
                        application_id,
                    ),
                )
                if prev_status != status:
                    self._insert_status_history(
                        conn=conn,
                        application_id=application_id,
                        email_id=None,
                        previous_status=prev_status,
                        new_status=status,
                        changed_at=now_iso,
                        source="manual",
                        note="Status updated in dashboard",
                        created_at=now_iso,
                    )
        finally:
            conn.close()

    def delete_application(self, application_id: int) -> None:
        """Delete an application and its status history transactionally."""
        conn = self._connect()
        try:
            with conn:
                row = conn.execute(
                    "SELECT id FROM applications WHERE id = ?",
                    (application_id,),
                ).fetchone()
                if row is None:
                    raise ValueError(f"Application {application_id} not found.")
                conn.execute(
                    "DELETE FROM applications WHERE id = ?",
                    (application_id,),
                )
        finally:
            conn.close()

    def resolve_review_item(
        self,
        review_id: int,
        action: str,
        target_application_id: int | None = None,
        company: str | None = None,
        role: str | None = None,
        status: str | None = None,
    ) -> int | None:
        """Resolve a pending review queue item ('merge', 'create_new', or 'dismiss')."""
        if action not in ("merge", "create_new", "dismiss"):
            raise ValueError("action must be 'merge', 'create_new', or 'dismiss'")

        now_iso = _utc_now_iso()
        conn = self._connect()
        try:
            with conn:
                review = conn.execute(
                    """
                    SELECT r.*, e.received_at, e.raw_payload_json, e.subject
                    FROM review_queue r
                    JOIN emails e ON e.id = r.email_id
                    WHERE r.id = ?
                    """,
                    (review_id,),
                ).fetchone()
                if review is None:
                    raise ValueError(f"Review item {review_id} not found.")
                if review["resolution"] != "pending":
                    raise ValueError(f"Review item {review_id} is already resolved.")

                email_id = int(review["email_id"])
                received_dt = _parse_iso(review["received_at"]) or datetime.now(timezone.utc)
                received_iso = _to_utc_iso(received_dt)

                if action == "dismiss":
                    conn.execute(
                        """
                        UPDATE review_queue
                        SET resolution = 'dismissed', resolved_at = ?
                        WHERE id = ?
                        """,
                        (now_iso, review_id),
                    )
                    conn.execute(
                        """
                        UPDATE emails
                        SET processing_state = 'ignored'
                        WHERE id = ?
                        """,
                        (email_id,),
                    )
                    return None

                chosen_status = status or review["proposed_status"] or ApplicationStatus.APPLIED.value
                ApplicationStatus(chosen_status)

                if action == "create_new":
                    chosen_company = (company or review["proposed_company"] or "").strip()
                    chosen_role = (role or review["proposed_role"] or "Unspecified Role").strip()
                    if not chosen_company:
                        raise ValueError("Company is required to create a new application.")
                    app_id = self._insert_application(
                        conn=conn,
                        company=chosen_company,
                        role=chosen_role,
                        status=chosen_status,
                        source="gmail",
                        applied_at=received_iso,
                        last_updated_at=received_iso,
                        location=None,
                        job_url=None,
                        notes=f"Created from review: {review['subject'] or ''}".strip(),
                        now_iso=now_iso,
                    )
                    self._insert_status_history(
                        conn=conn,
                        application_id=app_id,
                        email_id=email_id,
                        previous_status=None,
                        new_status=chosen_status,
                        changed_at=received_iso,
                        source="manual",
                        note="Created via review queue",
                        created_at=now_iso,
                    )
                    conn.execute(
                        """
                        UPDATE emails
                        SET application_id = ?, processing_state = 'processed', classification = 'job_application'
                        WHERE id = ?
                        """,
                        (app_id, email_id),
                    )
                    conn.execute(
                        """
                        UPDATE review_queue
                        SET resolution = 'created_new',
                            resolved_application_id = ?,
                            resolved_at = ?
                        WHERE id = ?
                        """,
                        (app_id, now_iso, review_id),
                    )
                    return app_id

                # action == 'merge'
                if target_application_id is None:
                    raise ValueError("target_application_id is required when merging.")
                app_row = conn.execute(
                    "SELECT * FROM applications WHERE id = ?",
                    (target_application_id,),
                ).fetchone()
                if app_row is None:
                    raise ValueError(f"Application {target_application_id} not found.")

                event = ExtractedJobEvent(
                    is_job_related=True,
                    confidence=1.0,
                    company=app_row["company"],
                    role=role or review["proposed_role"],
                    status=ApplicationStatus(chosen_status),
                    summary=f"Merged from review: {review['subject'] or ''}".strip(),
                )
                self._apply_event_to_existing_application(
                    conn=conn,
                    app_row=app_row,
                    email_id=email_id,
                    event=event,
                    received_at=received_dt,
                    now_iso=now_iso,
                )
                conn.execute(
                    """
                    UPDATE emails
                    SET application_id = ?, processing_state = 'processed', classification = 'job_application'
                    WHERE id = ?
                    """,
                    (target_application_id, email_id),
                )
                conn.execute(
                    """
                    UPDATE review_queue
                    SET resolution = 'merged',
                        resolved_application_id = ?,
                        resolved_at = ?
                    WHERE id = ?
                    """,
                    (target_application_id, now_iso, review_id),
                )
                return target_application_id
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Read queries for dashboard and Excel exporter
    # ------------------------------------------------------------------
    def list_applications(self) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT * FROM applications
                ORDER BY last_updated_at DESC, id DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def list_status_history(self, application_id: int | None = None) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            if application_id is not None:
                rows = conn.execute(
                    """
                    SELECT h.*, a.company, a.role
                    FROM status_history h
                    JOIN applications a ON a.id = h.application_id
                    WHERE h.application_id = ?
                    ORDER BY h.changed_at DESC, h.id DESC
                    """,
                    (application_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT h.*, a.company, a.role
                    FROM status_history h
                    JOIN applications a ON a.id = h.application_id
                    ORDER BY h.changed_at DESC, h.id DESC
                    """
                ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def list_pending_reviews(self) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT r.*, e.gmail_message_id, e.sender, e.subject, e.received_at, e.confidence
                FROM review_queue r
                JOIN emails e ON e.id = r.email_id
                WHERE r.resolution = 'pending'
                ORDER BY e.received_at DESC, r.id DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def list_recent_emails(self, limit: int = 100) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT id, gmail_message_id, thread_id, application_id, sender, subject,
                       received_at, privacy_decision, privacy_reason, classification,
                       extracted_status, confidence, processing_state, error_message, processed_at
                FROM emails
                ORDER BY received_at DESC, id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def get_summary_counts(self) -> dict[str, int]:
        conn = self._connect()
        try:
            counts: dict[str, int] = {s.value: 0 for s in ApplicationStatus}
            rows = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM applications GROUP BY status"
            ).fetchall()
            total = 0
            for row in rows:
                counts[row["status"]] = int(row["cnt"])
                total += int(row["cnt"])
            pending_reviews = conn.execute(
                "SELECT COUNT(*) AS cnt FROM review_queue WHERE resolution = 'pending'"
            ).fetchone()["cnt"]
            counts["Total"] = total
            counts["Pending Review"] = int(pending_reviews)
            return counts
        finally:
            conn.close()

    def get_email_summary_counts(self) -> dict[str, int]:
        """Return counts of logged emails grouped by processing_state and privacy_decision."""
        conn = self._connect()
        try:
            summary: dict[str, int] = {
                "total": 0,
                "processed": 0,
                "ignored": 0,
                "review_needed": 0,
                "failed": 0,
                "privacy_passed": 0,
                "privacy_blocked": 0,
            }
            state_rows = conn.execute(
                "SELECT processing_state, COUNT(*) AS cnt FROM emails GROUP BY processing_state"
            ).fetchall()
            for row in state_rows:
                state = row["processing_state"]
                cnt = int(row["cnt"])
                summary["total"] += cnt
                if state in summary:
                    summary[state] = cnt

            priv_rows = conn.execute(
                "SELECT privacy_decision, COUNT(*) AS cnt FROM emails GROUP BY privacy_decision"
            ).fetchall()
            for row in priv_rows:
                decision = row["privacy_decision"]
                cnt = int(row["cnt"])
                if decision == "passed":
                    summary["privacy_passed"] = cnt
                elif decision == "blocked":
                    summary["privacy_blocked"] = cnt
            return summary
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Internal transactional helpers
    # ------------------------------------------------------------------
    def _find_company_candidate_ids(
        self, conn: sqlite3.Connection, company: str | None
    ) -> list[int]:
        company_norm = normalize_company(company)
        if not company_norm:
            return []
        rows = conn.execute(
            "SELECT id FROM applications WHERE company_normalized = ? ORDER BY id",
            (company_norm,),
        ).fetchall()
        return [int(r["id"]) for r in rows]

    def _match_application(
        self,
        conn: sqlite3.Connection,
        thread_id: str,
        company: str,
        role: str | None,
    ) -> tuple[sqlite3.Row | None, list[int]]:
        """Match an extracted event conservatively.

        Returns (matched_row, ambiguous_candidate_ids).
        """
        # 1. Exact thread match from an already processed email.
        if thread_id:
            thread_row = conn.execute(
                """
                SELECT a.*
                FROM emails e
                JOIN applications a ON a.id = e.application_id
                WHERE e.thread_id = ? AND e.application_id IS NOT NULL
                ORDER BY e.received_at DESC
                LIMIT 1
                """,
                (thread_id,),
            ).fetchone()
            if thread_row is not None:
                return thread_row, []

        # 2. Normalized company match.
        company_norm = normalize_company(company)
        if not company_norm:
            return None, []

        company_rows = conn.execute(
            "SELECT * FROM applications WHERE company_normalized = ? ORDER BY id",
            (company_norm,),
        ).fetchall()
        if not company_rows:
            return None, []

        role_norm = normalize_role(role)
        if role_norm:
            exact_role_rows = [
                r for r in company_rows if r["role_normalized"] == role_norm
            ]
            if len(exact_role_rows) == 1:
                return exact_role_rows[0], []
            if len(exact_role_rows) > 1:
                return None, [int(r["id"]) for r in exact_role_rows]
            # Different role at the same company -> check if existing entry was
            # 'unspecified role' vs distinct position. Queue for review rather than
            # silently merging or duplicating when ambiguous.
            return None, [int(r["id"]) for r in company_rows]

        # Role is missing on the incoming email, but company already has application(s).
        if len(company_rows) == 1:
            return company_rows[0], []
        return None, [int(r["id"]) for r in company_rows]

    def _insert_application(
        self,
        conn: sqlite3.Connection,
        company: str,
        role: str,
        status: str,
        source: str,
        applied_at: str,
        last_updated_at: str,
        location: str | None,
        job_url: str | None,
        notes: str | None,
        now_iso: str,
    ) -> int:
        cursor = conn.execute(
            """
            INSERT INTO applications (
                company, company_normalized, role, role_normalized,
                status, source, applied_at, last_updated_at,
                location, job_url, notes, needs_review, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (
                company,
                normalize_company(company),
                role,
                normalize_role(role),
                status,
                source,
                applied_at,
                last_updated_at,
                location,
                job_url,
                notes,
                now_iso,
                now_iso,
            ),
        )
        return int(cursor.lastrowid)

    def _upsert_email_record(
        self,
        conn: sqlite3.Connection,
        message: EmailMessage,
        application_id: int | None,
        privacy_decision: str,
        privacy_reason: str | None,
        classification: str | None,
        extracted_status: str | None,
        confidence: float | None,
        processing_state: str,
        error_message: str | None,
        raw_payload_json: str | None,
        processed_at: str,
    ) -> int:
        received_iso = _to_utc_iso(message.received_at)
        conn.execute(
            """
            INSERT INTO emails (
                gmail_message_id, thread_id, application_id, sender, subject,
                received_at, internal_date_ms, privacy_decision, privacy_reason,
                classification, extracted_status, confidence, processing_state,
                error_message, raw_payload_json, processed_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(gmail_message_id) DO UPDATE SET
                thread_id = excluded.thread_id,
                application_id = excluded.application_id,
                sender = excluded.sender,
                subject = excluded.subject,
                received_at = excluded.received_at,
                internal_date_ms = excluded.internal_date_ms,
                privacy_decision = excluded.privacy_decision,
                privacy_reason = excluded.privacy_reason,
                classification = excluded.classification,
                extracted_status = excluded.extracted_status,
                confidence = excluded.confidence,
                processing_state = excluded.processing_state,
                error_message = excluded.error_message,
                raw_payload_json = excluded.raw_payload_json,
                processed_at = excluded.processed_at
            """,
            (
                message.message_id,
                message.thread_id,
                application_id,
                message.sender[:300],
                message.subject[:500],
                received_iso,
                message.internal_date_ms,
                privacy_decision,
                privacy_reason,
                classification,
                extracted_status,
                confidence,
                processing_state,
                error_message,
                raw_payload_json,
                processed_at,
            ),
        )
        row = conn.execute(
            "SELECT id FROM emails WHERE gmail_message_id = ?",
            (message.message_id,),
        ).fetchone()
        return int(row["id"])

    def _insert_status_history(
        self,
        conn: sqlite3.Connection,
        application_id: int,
        email_id: int | None,
        previous_status: str | None,
        new_status: str,
        changed_at: str,
        source: str,
        note: str | None,
        created_at: str,
    ) -> None:
        conn.execute(
            """
            INSERT INTO status_history (
                application_id, email_id, previous_status, new_status,
                changed_at, source, note, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                application_id,
                email_id,
                previous_status,
                new_status,
                changed_at,
                source,
                note,
                created_at,
            ),
        )

    def _upsert_review_item(
        self,
        conn: sqlite3.Connection,
        email_id: int,
        candidate_ids: list[int],
        proposed_company: str | None,
        proposed_role: str | None,
        proposed_status: str | None,
        reason: str,
        created_at: str,
    ) -> None:
        conn.execute(
            """
            INSERT INTO review_queue (
                email_id, candidate_application_ids, proposed_company,
                proposed_role, proposed_status, reason, resolution, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
            ON CONFLICT(email_id) DO UPDATE SET
                candidate_application_ids = excluded.candidate_application_ids,
                proposed_company = excluded.proposed_company,
                proposed_role = excluded.proposed_role,
                proposed_status = excluded.proposed_status,
                reason = excluded.reason,
                resolution = 'pending',
                resolved_application_id = NULL,
                resolved_at = NULL
            """,
            (
                email_id,
                json.dumps(candidate_ids),
                proposed_company,
                proposed_role,
                proposed_status,
                reason,
                created_at,
            ),
        )

    def _apply_event_to_existing_application(
        self,
        conn: sqlite3.Connection,
        app_row: sqlite3.Row,
        email_id: int,
        event: ExtractedJobEvent,
        received_at: datetime,
        now_iso: str,
    ) -> None:
        app_id = int(app_row["id"])
        received_iso = _to_utc_iso(received_at)

        latest_hist_row = conn.execute(
            """
            SELECT changed_at FROM status_history
            WHERE application_id = ?
            ORDER BY changed_at DESC, id DESC
            LIMIT 1
            """,
            (app_id,),
        ).fetchone()
        latest_event_dt = (
            _parse_iso(latest_hist_row["changed_at"])
            if latest_hist_row is not None
            else _parse_iso(app_row["last_updated_at"])
        )

        current_status = app_row["status"]
        new_status = event.status.value if event.status else current_status
        advance = should_advance_status(
            current_status=current_status,
            current_latest_event_at=latest_event_dt,
            new_status=new_status,
            new_event_at=received_at,
        )

        updated_status = new_status if advance else current_status

        existing_applied_dt = _parse_iso(app_row["applied_at"])
        updated_applied_at = app_row["applied_at"]
        if (
            new_status == ApplicationStatus.APPLIED.value
            and (existing_applied_dt is None or received_at < existing_applied_dt)
        ):
            updated_applied_at = received_iso

        existing_last_dt = _parse_iso(app_row["last_updated_at"])
        updated_last_at = (
            received_iso
            if (existing_last_dt is None or received_at > existing_last_dt)
            else app_row["last_updated_at"]
        )

        # Fill missing metadata conservatively without overwriting user-curated fields.
        updated_role = app_row["role"]
        updated_role_norm = app_row["role_normalized"]
        if updated_role == "Unspecified Role" and event.role:
            updated_role = event.role
            updated_role_norm = normalize_role(event.role)

        updated_location = app_row["location"] or event.location
        updated_url = app_row["job_url"] or event.job_url
        updated_notes = app_row["notes"] or event.summary

        conn.execute(
            """
            UPDATE applications
            SET role = ?,
                role_normalized = ?,
                status = ?,
                applied_at = ?,
                last_updated_at = ?,
                location = ?,
                job_url = ?,
                notes = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                updated_role,
                updated_role_norm,
                updated_status,
                updated_applied_at,
                updated_last_at,
                updated_location,
                updated_url,
                updated_notes,
                now_iso,
                app_id,
            ),
        )

        if advance:
            self._insert_status_history(
                conn=conn,
                application_id=app_id,
                email_id=email_id,
                previous_status=current_status,
                new_status=new_status,
                changed_at=received_iso,
                source="gmail",
                note=event.summary,
                created_at=now_iso,
            )
