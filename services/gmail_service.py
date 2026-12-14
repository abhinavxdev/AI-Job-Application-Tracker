"""Read-only Gmail OAuth client and paginated candidate message fetcher."""

from __future__ import annotations

import base64
import json
import logging
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from services.models import EmailMessage
from utils.text import clean_whitespace, html_to_text


logger = logging.getLogger("job_tracker.gmail")

GMAIL_READONLY_SCOPE: tuple[str, ...] = ("https://www.googleapis.com/auth/gmail.readonly",)

# Candidate query narrows retrieval before the deterministic local privacy gate runs.
CANDIDATE_KEYWORDS_QUERY = (
    "(application OR applied OR interview OR assessment OR offer OR recruiter "
    "OR hiring OR talent OR challenge OR \"take-home\" OR career OR candidacy "
    "OR position OR resume OR shortlisted OR screening OR hackerrank OR codesignal "
    "OR \"next steps\" OR \"thank you for your interest\" OR greenhouse OR lever "
    "OR workday OR ashby)"
)


class GmailAuthError(RuntimeError):
    """Raised when Gmail OAuth credentials are missing or cannot be refreshed."""


def validate_client_secrets_json(raw_bytes: bytes) -> dict[str, Any]:
    """Validate that uploaded bytes are a Google OAuth client secret JSON."""
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Uploaded file is not valid UTF-8 JSON.") from exc

    if not isinstance(data, dict):
        raise ValueError("OAuth client secret JSON must be an object.")

    section = data.get("installed") or data.get("web")
    if not isinstance(section, dict) or not section.get("client_id") or not section.get("client_secret"):
        raise ValueError(
            "JSON must contain an 'installed' (Desktop app) or 'web' section with 'client_id' and 'client_secret'."
        )
    return data


def build_candidate_query(after_epoch_seconds: int) -> str:
    """Construct a Gmail search query bounded by a UTC epoch timestamp."""
    bounded_ts = max(0, int(after_epoch_seconds))
    return f"{CANDIDATE_KEYWORDS_QUERY} after:{bounded_ts}"


def _decode_base64url(data: str | None) -> str:
    if not data:
        return ""
    padded = data + "=" * (-len(data) % 4)
    raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    return raw.decode("utf-8", errors="replace")


def _extract_body_text(payload: dict[str, Any]) -> str:
    """Extract readable body text from MIME payload, preferring text/plain."""
    plain_parts: list[str] = []
    html_parts: list[str] = []

    def walk(part: dict[str, Any]) -> None:
        mime_type = (part.get("mimeType") or "").split(";")[0].strip().lower()
        body_data = (part.get("body") or {}).get("data")
        if body_data:
            if mime_type == "text/plain":
                plain_parts.append(_decode_base64url(body_data))
            elif mime_type == "text/html":
                html_parts.append(_decode_base64url(body_data))
        for child in part.get("parts") or ():
            walk(child)

    walk(payload)
    if plain_parts:
        return clean_whitespace("\n".join(plain_parts))
    if html_parts:
        return html_to_text("\n".join(html_parts))
    return ""


def parse_gmail_message(raw_msg: dict[str, Any]) -> EmailMessage:
    """Convert a Gmail API message resource into an EmailMessage model."""
    payload = raw_msg.get("payload") or {}
    headers = {
        (h.get("name") or "").lower(): (h.get("value") or "")
        for h in payload.get("headers") or ()
    }
    internal_ms = int(raw_msg.get("internalDate") or 0)

    received_dt: datetime | None = None
    date_header = headers.get("date")
    if date_header:
        try:
            parsed = parsedate_to_datetime(date_header)
            received_dt = (
                parsed.replace(tzinfo=timezone.utc)
                if parsed.tzinfo is None
                else parsed.astimezone(timezone.utc)
            )
        except (TypeError, ValueError):
            received_dt = None

    if received_dt is None:
        received_dt = datetime.fromtimestamp(internal_ms / 1000.0, tz=timezone.utc)

    return EmailMessage(
        message_id=str(raw_msg["id"]),
        thread_id=str(raw_msg.get("threadId") or raw_msg["id"]),
        sender=headers.get("from", ""),
        subject=headers.get("subject", ""),
        received_at=received_dt,
        internal_date_ms=internal_ms,
        snippet=raw_msg.get("snippet") or "",
        body_text=_extract_body_text(payload),
    )


class GmailService:
    """Manages read-only Gmail OAuth credentials and message retrieval."""

    def __init__(
        self,
        client_secrets_path: Path,
        token_path: Path,
        service: Any | None = None,
    ) -> None:
        self.client_secrets_path = client_secrets_path
        self.token_path = token_path
        self._service = service

    def authorize_interactive(self) -> Path:
        """Run local InstalledAppFlow with gmail.readonly scope and persist token."""
        if not self.client_secrets_path.exists():
            raise GmailAuthError(
                f"Google client secrets file not found at {self.client_secrets_path}. "
                "Download an OAuth Desktop Client JSON from Google Cloud Console."
            )
        flow = InstalledAppFlow.from_client_secrets_file(
            str(self.client_secrets_path),
            scopes=list(GMAIL_READONLY_SCOPE),
        )
        creds = flow.run_local_server(port=0)
        self._save_credentials(creds)
        logger.info("Gmail read-only OAuth token saved successfully.")
        return self.token_path

    def create_auth_url(self) -> tuple[str, str | None]:
        """Generate a Google OAuth consent URL and PKCE code_verifier for headless/cloud."""
        if not self.client_secrets_path.exists():
            raise GmailAuthError(
                f"Google client secrets file not found at {self.client_secrets_path}."
            )
        flow = InstalledAppFlow.from_client_secrets_file(
            str(self.client_secrets_path),
            scopes=list(GMAIL_READONLY_SCOPE),
            redirect_uri="http://localhost",
        )
        auth_url, _ = flow.authorization_url(
            access_type="offline",
            include_granted_scopes="true",
            prompt="consent",
        )
        return auth_url, getattr(flow, "code_verifier", None)

    def exchange_code_for_token(
        self,
        code_or_redirect_url: str,
        code_verifier: str | None = None,
    ) -> Path:
        """Exchange an authorization code or redirected localhost URL for a token."""
        raw = code_or_redirect_url.strip()
        if not raw:
            raise GmailAuthError("Authorization code or redirected URL is required.")

        code = raw
        if raw.startswith(("http://", "https://")):
            parsed = urlparse(raw)
            params = parse_qs(parsed.query)
            if "error" in params:
                raise GmailAuthError(f"Google OAuth returned error: {params['error'][0]}")
            if "code" not in params or not params["code"]:
                raise GmailAuthError("No 'code' parameter found in the pasted URL.")
            code = params["code"][0]

        flow = InstalledAppFlow.from_client_secrets_file(
            str(self.client_secrets_path),
            scopes=list(GMAIL_READONLY_SCOPE),
            redirect_uri="http://localhost",
        )
        if code_verifier is not None:
            flow.code_verifier = code_verifier
        flow.fetch_token(code=code)
        self._save_credentials(flow.credentials)
        logger.info("Gmail read-only OAuth token saved via manual code exchange.")
        return self.token_path

    def disconnect(self) -> bool:
        """Remove the local OAuth token so another Gmail account can be connected."""
        self._service = None
        if self.token_path.exists():
            self.token_path.unlink()
            logger.info("Removed local Gmail OAuth token.")
            return True
        return False

    def _save_credentials(self, creds: Credentials) -> None:
        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        self.token_path.write_text(creds.to_json(), encoding="utf-8")

    def _load_credentials(self) -> Credentials:
        if not self.token_path.exists():
            raise GmailAuthError(
                f"Gmail OAuth token not found at {self.token_path}. "
                "Run `python main.py --auth-gmail` first."
            )
        creds = Credentials.from_authorized_user_file(
            str(self.token_path),
            scopes=list(GMAIL_READONLY_SCOPE),
        )
        if creds.valid:
            return creds
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
            self._save_credentials(creds)
            logger.info("Refreshed Gmail OAuth access token.")
            return creds
        raise GmailAuthError(
            "Gmail OAuth token is invalid or expired without a refresh token. "
            "Re-run `python main.py --auth-gmail`."
        )

    def _get_service(self) -> Any:
        if self._service is None:
            creds = self._load_credentials()
            self._service = build("gmail", "v1", credentials=creds, cache_discovery=False)
        return self._service

    def fetch_candidate_messages(
        self,
        after_epoch_seconds: int,
        max_results: int = 100,
    ) -> list[EmailMessage]:
        """Search and fetch candidate Gmail messages ordered oldest-first."""
        if max_results <= 0:
            return []
        service = self._get_service()
        query = build_candidate_query(after_epoch_seconds)
        logger.info("Searching Gmail with query window after=%s", after_epoch_seconds)

        message_refs: list[dict[str, Any]] = []
        page_token: str | None = None
        while len(message_refs) < max_results:
            batch_limit = min(100, max_results - len(message_refs))
            req = service.users().messages().list(
                userId="me",
                q=query,
                maxResults=batch_limit,
                pageToken=page_token,
            )
            resp = req.execute()
            message_refs.extend(resp.get("messages") or [])
            page_token = resp.get("nextPageToken")
            if not page_token:
                break

        messages: list[EmailMessage] = []
        for ref in message_refs:
            raw = (
                service.users()
                .messages()
                .get(userId="me", id=ref["id"], format="full")
                .execute()
            )
            messages.append(parse_gmail_message(raw))

        messages.sort(key=lambda m: m.internal_date_ms)
        logger.info("Fetched %d candidate Gmail message(s).", len(messages))
        return messages
