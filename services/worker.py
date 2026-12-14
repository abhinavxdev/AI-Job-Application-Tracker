"""Independent background sync worker orchestrating Gmail -> Privacy -> Groq -> SQLite -> Excel."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from config.settings import Settings
from database.repository import JobTrackerRepository
from services.excel_service import export_applications_to_excel
from services.gmail_service import GmailService
from services.groq_service import (
    ExternalProcessingDisabledError,
    ExtractionError,
    GroqExtractor,
    MissingGroqCredentialsError,
)
from services.models import PollRunSummary
from services.privacy_gate import LocalPrivacyGate


logger = logging.getLogger("job_tracker.worker")


class JobTrackerWorker:
    """Runs single or scheduled synchronization cycles into SQLite and Excel."""

    def __init__(
        self,
        settings: Settings,
        repository: JobTrackerRepository | None = None,
        gmail_service: GmailService | None = None,
        privacy_gate: LocalPrivacyGate | None = None,
        extractor: GroqExtractor | None = None,
    ) -> None:
        self.settings = settings
        self.repo = repository or JobTrackerRepository(settings.database_path)
        self.gmail = gmail_service or GmailService(
            client_secrets_path=settings.google_client_secrets,
            token_path=settings.google_token,
        )
        self.privacy_gate = privacy_gate or LocalPrivacyGate()
        self.extractor = extractor or GroqExtractor(
            api_key=settings.groq_api_key,
            model=settings.groq_model,
            enable_external_llm=settings.enable_external_llm,
        )

    def _compute_search_after_epoch(self) -> int:
        cursor_ms = self.repo.get_sync_cursor_ms()
        if cursor_ms is not None:
            overlap_sec = self.settings.poll_overlap_minutes * 60
            return max(0, (cursor_ms // 1000) - overlap_sec)
        lookback_dt = datetime.now(timezone.utc) - timedelta(
            days=self.settings.initial_lookback_days
        )
        return max(0, int(lookback_dt.timestamp()))

    def run_once(self, privacy_only: bool = False) -> PollRunSummary:
        """Execute one poll-and-export cycle."""
        self.repo.init_schema()
        summary = PollRunSummary(mode="privacy_only" if privacy_only else "full")

        after_epoch = self._compute_search_after_epoch()
        messages = self.gmail.fetch_candidate_messages(
            after_epoch_seconds=after_epoch,
            max_results=self.settings.max_results_per_poll,
        )
        summary.fetched_count = len(messages)

        max_safe_cursor_ms: int | None = None
        min_failed_ms: int | None = None

        for msg in messages:
            if self.repo.is_message_already_handled(msg.message_id):
                summary.skipped_existing_count += 1
                continue

            gate_result = self.privacy_gate.evaluate(msg)
            if not gate_result.allowed:
                if not privacy_only:
                    self.repo.record_privacy_blocked_email(msg, gate_result)
                    max_safe_cursor_ms = max(max_safe_cursor_ms or 0, msg.internal_date_ms)
                summary.blocked_privacy_count += 1
                continue

            if privacy_only:
                logger.info(
                    "Privacy-only mode: message %s passed local gate (%s); skipping Groq.",
                    msg.message_id,
                    ",".join(gate_result.matched_signals),
                )
                continue

            try:
                event = self.extractor.extract(gate_result.sanitized_text)
            except (ExternalProcessingDisabledError, MissingGroqCredentialsError):
                raise
            except ExtractionError as exc:
                self.repo.record_failed_email(
                    message=msg,
                    error_message=str(exc),
                    privacy_decision="passed",
                    privacy_reason=gate_result.reason,
                )
                summary.failed_count += 1
                min_failed_ms = (
                    msg.internal_date_ms
                    if min_failed_ms is None
                    else min(min_failed_ms, msg.internal_date_ms)
                )
                continue

            outcome = self.repo.ingest_extracted_event(
                message=msg,
                gate_result=gate_result,
                event=event,
                confidence_threshold=self.settings.confidence_threshold,
            )
            if outcome == "ignored":
                summary.non_job_count += 1
            elif outcome == "review_needed":
                summary.review_queued_count += 1
            else:
                summary.processed_count += 1

            max_safe_cursor_ms = max(max_safe_cursor_ms or 0, msg.internal_date_ms)

        if not privacy_only and max_safe_cursor_ms is not None:
            if min_failed_ms is not None:
                # Hold cursor before the earliest failed message so it remains retryable.
                bounded_cursor = min(max_safe_cursor_ms, max(0, min_failed_ms - 1))
                if bounded_cursor > 0:
                    self.repo.update_sync_cursor_ms(bounded_cursor)
            else:
                self.repo.update_sync_cursor_ms(max_safe_cursor_ms)

        if not privacy_only:
            try:
                export_applications_to_excel(
                    repo=self.repo,
                    excel_path=self.settings.excel_path,
                    timezone_name=self.settings.timezone,
                )
                summary.excel_updated = True
            except Exception as exc:
                logger.error(
                    "Excel export failed (SQLite commit remains authoritative): %s", exc
                )
                summary.excel_updated = False

        logger.info("Poll cycle complete: %s", summary.model_dump_json())
        return summary
