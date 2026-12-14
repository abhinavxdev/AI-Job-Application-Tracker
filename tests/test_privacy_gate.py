"""Tests for the deterministic local privacy gate and PII redaction."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from services.models import EmailMessage
from services.privacy_gate import LocalPrivacyGate


def _make_email(
    sender: str = "no-reply@greenhouse.io",
    subject: str = "Thank you for applying to Acme Corp",
    body: str = "We received your application for Backend Engineer.",
) -> EmailMessage:
    return EmailMessage(
        message_id="msg-1",
        thread_id="thr-1",
        sender=sender,
        subject=subject,
        received_at=datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc),
        internal_date_ms=1777636800000,
        snippet=body[:100],
        body_text=body,
    )


class PrivacyGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.gate = LocalPrivacyGate()

    def test_allows_job_application_and_redacts_pii(self) -> None:
        msg = _make_email(
            sender="Alice Recruiter <alice@acme.com>",
            subject="Interview invitation - Backend Engineer",
            body=(
                "Hi, please call me at 415-555-0199 or use "
                "https://acme.com/schedule?token=supersecret123 for your interview. "
                "SSN 123-45-6789."
            ),
        )
        result = self.gate.evaluate(msg)
        self.assertTrue(result.allowed)
        self.assertIn("[REDACTED_PHONE]", result.sanitized_text)
        self.assertIn("[REDACTED_NUMBER]", result.sanitized_text)
        self.assertNotIn("supersecret123", result.sanitized_text)
        self.assertNotIn("415-555-0199", result.sanitized_text)
        self.assertNotIn("123-45-6789", result.sanitized_text)

    def test_blocks_otp_and_verification_codes(self) -> None:
        msg = _make_email(
            sender="no-reply@myworkdayjobs.com",
            subject="Your verification code for candidate portal",
            body="Your one-time password (OTP) is 482910.",
        )
        result = self.gate.evaluate(msg)
        self.assertFalse(result.allowed)
        self.assertEqual(result.reason, "blocked_sensitive_content")
        self.assertIn("otp_or_verification_code", result.blocked_signals)

    def test_blocks_financial_and_order_emails(self) -> None:
        bank_msg = _make_email(
            sender="alerts@bank.example",
            subject="Your monthly bank statement is ready",
            body="View your account statement online.",
        )
        self.assertFalse(self.gate.evaluate(bank_msg).allowed)

        order_msg = _make_email(
            sender="orders@shop.example",
            subject="Order confirmation #12345",
            body="Your order has shipped with tracking number 1Z999.",
        )
        self.assertFalse(self.gate.evaluate(order_msg).allowed)

    def test_blocks_unrelated_emails_without_job_signals(self) -> None:
        msg = _make_email(
            sender="friend@example.com",
            subject="Weekend lunch?",
            body="Hey, want to grab tacos on Saturday?",
        )
        result = self.gate.evaluate(msg)
        self.assertFalse(result.allowed)
        self.assertEqual(result.reason, "no_job_signals")


if __name__ == "__main__":
    unittest.main()
