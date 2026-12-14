"""Deterministic local privacy gate and PII redactor prior to Groq calls."""

from __future__ import annotations

import re

from services.models import EmailMessage, PrivacyGateResult


_ATS_DOMAINS: tuple[str, ...] = (
    "greenhouse.io",
    "lever.co",
    "myworkdayjobs.com",
    "workday.com",
    "ashbyhq.com",
    "icims.com",
    "smartrecruiters.com",
    "taleo.net",
    "jobvite.com",
    "bamboohr.com",
    "rippling.com",
    "breezy.hr",
    "jazzhr.com",
    "recruitee.com",
    "workable.com",
    "hackerrank.com",
    "codesignal.com",
    "codility.com",
    "karat.com",
    "hirevue.com",
)

_JOB_KEYWORDS: tuple[str, ...] = (
    "thank you for applying",
    "thanks for applying",
    "application received",
    "your application",
    "application for",
    "applied to",
    "application status",
    "job application",
    "coding assessment",
    "technical assessment",
    "online assessment",
    "coding challenge",
    "technical round",
    "hr round",
    "take-home",
    "take home",
    "interview",
    "phone screen",
    "screening",
    "shortlisted",
    "next steps",
    "thank you for your interest",
    "received your resume",
    "recruiter",
    "talent acquisition",
    "hiring team",
    "hiring manager",
    "offer letter",
    "job offer",
    "offer of employment",
    "moved forward with other candidates",
    "not moving forward",
    "other candidates whose qualifications",
    "regret to inform",
    "position",
    "candidacy",
    "candidate",
)

_BLOCK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "otp_or_verification_code",
        re.compile(
            r"\b(?:one[- ]time\s+password|otp|verification\s+code|security\s+code|"
            r"2fa\s+code|passcode|login\s+code)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "password_or_security_alert",
        re.compile(
            r"\b(?:reset\s+your\s+password|password\s+reset|suspicious\s+sign[- ]in|"
            r"new\s+login\s+detected)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "banking_or_financial",
        re.compile(
            r"\b(?:bank\s+statement|account\s+statement|credit\s+card\s+statement|"
            r"wire\s+transfer|tax\s+return|1099|w-2|routing\s+number|"
            r"transaction\s+alert|upi\s+transaction|payment\s+receipt)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "medical_or_health",
        re.compile(
            r"\b(?:medical\s+record|lab\s+results|prescription|diagnosis|"
            r"patient\s+portal|explanation\s+of\s+benefits)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "ecommerce_order_receipt",
        re.compile(
            r"\b(?:your\s+order\s+has\s+shipped|tracking\s+number|delivery\s+update|"
            r"invoice\s+#|order\s+confirmation)\b",
            re.IGNORECASE,
        ),
    ),
)

# PII redaction regexes applied to text before sending externally.
_SSN_OR_CARD_RE = re.compile(r"\b(?:\d{3}-\d{2}-\d{4}|(?:\d[ -]?){13,19})\b")
_PHONE_RE = re.compile(r"(?<!\w)(?:\+?\d{1,3}[\s.-]?)?(?:\(\d{3}\)|\d{3})[\s.-]\d{3}[\s.-]\d{4}(?!\w)")
_URL_SECRET_QUERY_RE = re.compile(
    r"([?&](?:token|code|auth|key|secret|signature|sig|session|jwt)=)[^&\s]+",
    re.IGNORECASE,
)
_EMAIL_ADDR_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@([A-Za-z0-9.\-]+\.[A-Za-z]{2,})\b")


def sanitize_for_llm(message: EmailMessage, max_chars: int = 4000) -> str:
    """Redact common PII and bound payload size before sending text to Groq."""
    sender_domain_hint = _EMAIL_ADDR_RE.sub(r"[email]@\1", message.sender)
    combined = (
        f"Sender: {sender_domain_hint}\n"
        f"Subject: {message.subject}\n"
        f"Received-UTC: {message.received_at.isoformat()}\n\n"
        f"{message.body_text or message.snippet}"
    )
    redacted = _SSN_OR_CARD_RE.sub("[REDACTED_NUMBER]", combined)
    redacted = _PHONE_RE.sub("[REDACTED_PHONE]", redacted)
    redacted = _URL_SECRET_QUERY_RE.sub(r"\1[REDACTED]", redacted)
    redacted = _EMAIL_ADDR_RE.sub(r"[email]@\1", redacted)
    if len(redacted) > max_chars:
        redacted = redacted[:max_chars] + "\n...[TRUNCATED]"
    return redacted


class LocalPrivacyGate:
    """Conservative deterministic filter deciding whether an email may reach Groq."""

    def __init__(self, max_chars: int = 4000) -> None:
        self.max_chars = max_chars

    def evaluate(self, message: EmailMessage) -> PrivacyGateResult:
        """Return whether the message passes local privacy checks, plus redacted text."""
        haystack = "\n".join(
            part for part in (message.sender, message.subject, message.snippet, message.body_text) if part
        ).strip()
        if not haystack:
            return PrivacyGateResult(
                allowed=False,
                reason="empty_message",
                blocked_signals=["empty_content"],
            )

        lowered = haystack.lower()
        sender_lower = message.sender.lower()

        blocked_signals = [
            name for name, pattern in _BLOCK_PATTERNS if pattern.search(haystack)
        ]
        if blocked_signals:
            return PrivacyGateResult(
                allowed=False,
                reason="blocked_sensitive_content",
                blocked_signals=blocked_signals,
            )

        matched_signals: list[str] = []
        for domain in _ATS_DOMAINS:
            if domain in sender_lower or domain in lowered:
                matched_signals.append(f"ats:{domain}")

        for kw in _JOB_KEYWORDS:
            if kw in lowered:
                matched_signals.append(f"kw:{kw}")

        if not matched_signals:
            return PrivacyGateResult(
                allowed=False,
                reason="no_job_signals",
            )

        return PrivacyGateResult(
            allowed=True,
            reason="matched_job_signals",
            matched_signals=matched_signals[:10],
            sanitized_text=sanitize_for_llm(message, max_chars=self.max_chars),
        )
