"""Pydantic domain models and status progression rules."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class ApplicationStatus(str, Enum):
    """Supported job application lifecycle statuses."""

    APPLIED = "Applied"
    ASSESSMENT = "Assessment"
    INTERVIEW = "Interview"
    OFFER = "Offer"
    REJECTED = "Rejected"
    WITHDRAWN = "Withdrawn"


STATUS_VALUES: tuple[str, ...] = tuple(s.value for s in ApplicationStatus)

# Progression rank used to avoid regressing status on out-of-order emails.
STATUS_RANK: dict[ApplicationStatus, int] = {
    ApplicationStatus.APPLIED: 1,
    ApplicationStatus.ASSESSMENT: 2,
    ApplicationStatus.INTERVIEW: 3,
    ApplicationStatus.OFFER: 4,
    ApplicationStatus.REJECTED: 5,
    ApplicationStatus.WITHDRAWN: 5,
}


def should_advance_status(
    current_status: str,
    current_latest_event_at: datetime | None,
    new_status: str,
    new_event_at: datetime,
) -> bool:
    """Return True if an incoming email should update the application's current status.

    Out-of-order messages older than the latest recorded status event do not
    regress the application's status. Even for newer messages, an earlier stage
    (e.g. Applied) will not overwrite a further stage (e.g. Interview or Offer)
    unless an operator updates it manually.
    """
    try:
        curr_enum = ApplicationStatus(current_status)
        new_enum = ApplicationStatus(new_status)
    except ValueError:
        return False

    if current_latest_event_at is not None and new_event_at < current_latest_event_at:
        return False

    if curr_enum == new_enum:
        return False

    # Terminal states (Rejected / Withdrawn) do not automatically move backward
    # unless a newer Offer arrives (rare, e.g., reconsideration).
    if curr_enum in (ApplicationStatus.REJECTED, ApplicationStatus.WITHDRAWN):
        return new_enum == ApplicationStatus.OFFER

    return STATUS_RANK[new_enum] >= STATUS_RANK[curr_enum]


class EmailMessage(BaseModel):
    """Normalized Gmail message fetched with read-only scope."""

    message_id: str = Field(min_length=1)
    thread_id: str = Field(min_length=1)
    sender: str = ""
    subject: str = ""
    received_at: datetime
    internal_date_ms: int = Field(ge=0)
    snippet: str = ""
    body_text: str = ""


class PrivacyGateResult(BaseModel):
    """Outcome of the deterministic local privacy gate."""

    allowed: bool
    reason: str
    matched_signals: list[str] = Field(default_factory=list)
    blocked_signals: list[str] = Field(default_factory=list)
    sanitized_text: str = ""


class ExtractedJobEvent(BaseModel):
    """Validated structured output returned by the Groq extractor."""

    is_job_related: bool
    confidence: float = Field(ge=0.0, le=1.0)
    company: str | None = None
    role: str | None = None
    status: ApplicationStatus | None = None
    location: str | None = None
    job_url: str | None = None
    summary: str | None = None

    @field_validator("company", "role", "location", "job_url", "summary", mode="before")
    @classmethod
    def strip_blank_strings(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped if stripped else None
        return value

    @field_validator("status", mode="before")
    @classmethod
    def normalize_status(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, str):
            cleaned = value.strip()
            if not cleaned:
                return None
            for status in ApplicationStatus:
                if status.value.lower() == cleaned.lower():
                    return status.value
        return value


class PollRunSummary(BaseModel):
    """Telemetry summary returned by one worker sync cycle."""

    fetched_count: int = 0
    skipped_existing_count: int = 0
    blocked_privacy_count: int = 0
    non_job_count: int = 0
    processed_count: int = 0
    review_queued_count: int = 0
    failed_count: int = 0
    excel_updated: bool = False
    mode: Literal["full", "privacy_only"] = "full"
