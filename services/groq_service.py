"""Groq LLM structured extraction service with Pydantic validation."""

from __future__ import annotations

import logging
from typing import Any

from groq import Groq
from pydantic import SecretStr, ValidationError

from services.models import ExtractedJobEvent


logger = logging.getLogger("job_tracker.groq")

_SYSTEM_PROMPT = """You extract structured job application updates from a single email.
Return ONLY a valid JSON object matching this exact schema:
{
  "is_job_related": boolean,
  "confidence": number between 0.0 and 1.0,
  "company": string or null,
  "role": string or null,
  "status": one of ["Applied", "Assessment", "Interview", "Offer", "Rejected", "Withdrawn"] or null,
  "location": string or null,
  "job_url": string or null,
  "summary": short one-sentence string or null
}

Rules:
- Set is_job_related=false if the email is marketing, a job alert digest, newsletter, security alert, or unrelated to an actual application the user submitted or was invited to.
- Do not invent company names or roles not supported by the email.
- Map status carefully:
  - "Applied": application confirmation / received
  - "Assessment": coding test, HackerRank, CodeSignal, take-home assignment
  - "Interview": recruiter screen, phone/video interview, onsite, scheduling
  - "Offer": verbal or written job offer
  - "Rejected": rejection / moving forward with other candidates
  - "Withdrawn": candidate withdrew application
- Keep summary concise and do not include personal phone numbers or tokens.
"""


class ExternalProcessingDisabledError(RuntimeError):
    """Raised when external Groq processing has not been explicitly enabled."""


class MissingGroqCredentialsError(RuntimeError):
    """Raised when JOB_TRACKER_GROQ_API_KEY is missing."""


class ExtractionError(RuntimeError):
    """Raised when Groq fails or returns invalid structured output."""


class GroqExtractor:
    """Extracts and validates job application events via Groq."""

    def __init__(
        self,
        api_key: SecretStr | None,
        model: str,
        enable_external_llm: bool,
        client: Any | None = None,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.enable_external_llm = enable_external_llm
        self._client = client

    def _ensure_ready(self) -> Any:
        if not self.enable_external_llm:
            raise ExternalProcessingDisabledError(
                "External LLM processing is disabled. Review the privacy gate in README.md "
                "and set JOB_TRACKER_ENABLE_EXTERNAL_LLM=true in .env to enable Groq requests."
            )
        if self._client is not None:
            return self._client
        if self.api_key is None or not self.api_key.get_secret_value().strip():
            raise MissingGroqCredentialsError(
                "JOB_TRACKER_GROQ_API_KEY is missing. Add it to .env before running Groq extraction."
            )
        self._client = Groq(api_key=self.api_key.get_secret_value())
        return self._client

    def extract(self, sanitized_text: str) -> ExtractedJobEvent:
        """Send locally redacted email text to Groq and validate JSON output."""
        client = self._ensure_ready()
        try:
            response = client.chat.completions.create(
                model=self.model,
                temperature=0.0,
                response_format={"type": "json_object"},
                messages=[
                    {"role": "system", "content": _SYSTEM_PROMPT},
                    {"role": "user", "content": sanitized_text},
                ],
            )
            content = response.choices[0].message.content
            if not content:
                raise ExtractionError("Groq returned an empty response.")
            return ExtractedJobEvent.model_validate_json(content)
        except (ExternalProcessingDisabledError, MissingGroqCredentialsError):
            raise
        except (ValidationError, ValueError, KeyError, IndexError, AttributeError) as exc:
            logger.warning("Groq output validation failed: %s", exc)
            raise ExtractionError(f"Invalid structured output from Groq: {exc}") from exc
        except Exception as exc:
            logger.warning("Groq API call failed: %s", exc)
            raise ExtractionError(f"Groq request failed: {exc}") from exc
