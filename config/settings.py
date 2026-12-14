"""Validated environment configuration; importing this module has no side effects."""

from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """Configuration shared by the future dashboard and worker processes.

    Paths resolve relative to the project, not the caller's working directory.
    Secrets are optional here because Stage 1 does not contact external APIs;
    the relevant service must validate them before use.
    """

    model_config = SettingsConfigDict(
        env_prefix="JOB_TRACKER_",
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    groq_api_key: SecretStr | None = None
    groq_model: str = Field(default="llama-3.3-70b-versatile", min_length=1)
    google_client_secrets: Path = Path("credentials/client_secret.json")
    google_token: Path = Path("credentials/token.json")
    database_path: Path = Path("data/job_tracker.sqlite3")
    excel_path: Path = Path("data/job_applications.xlsx")
    log_path: Path = Path("logs/job_tracker.log")
    timezone: str = "Asia/Kolkata"
    poll_interval_minutes: int = Field(default=5, ge=1, le=1440)
    poll_overlap_minutes: int = Field(default=60, ge=0, le=1440)
    initial_lookback_days: int = Field(default=30, ge=1, le=3650)
    max_results_per_poll: int = Field(default=100, ge=1, le=500)
    confidence_threshold: float = Field(default=0.7, ge=0.0, le=1.0)
    enable_external_llm: bool = False
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    @field_validator("groq_api_key", mode="before")
    @classmethod
    def empty_key_is_missing(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator(
        "google_client_secrets", "google_token", "database_path", "excel_path",
        "log_path", mode="after",
    )
    @classmethod
    def resolve_project_path(cls, value: Path) -> Path:
        path = value.expanduser()
        return (path if path.is_absolute() else PROJECT_ROOT / path).resolve()

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("timezone must be a valid IANA time zone") from exc
        return value


def main() -> None:
    """Perform a local, secret-free configuration check."""
    settings = Settings()
    print("Configuration loaded successfully (no external services contacted).")
    print(f"Project root: {PROJECT_ROOT}")
    print(f"Time zone: {settings.timezone}")
    print(f"Polling interval: {settings.poll_interval_minutes} minutes")
    print(f"Initial lookback: {settings.initial_lookback_days} days")
    print(f"Database: {settings.database_path}")
    print(f"Workbook: {settings.excel_path}")


if __name__ == "__main__":
    main()
