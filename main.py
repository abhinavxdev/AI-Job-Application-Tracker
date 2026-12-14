"""CLI and APScheduler worker entrypoint for the job application tracker."""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.interval import IntervalTrigger

from config.settings import Settings
from database.repository import JobTrackerRepository
from services.excel_service import export_applications_to_excel
from services.gmail_service import GmailAuthError, GmailService
from services.groq_service import (
    ExternalProcessingDisabledError,
    MissingGroqCredentialsError,
)
from services.worker import JobTrackerWorker
from utils.logging_setup import configure_logging


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="AI-powered job application tracker worker."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--auth-gmail",
        action="store_true",
        help="Run interactive OAuth flow for read-only Gmail access and save token.",
    )
    mode.add_argument(
        "--init-db",
        action="store_true",
        help="Initialize the SQLite database schema and exit.",
    )
    mode.add_argument(
        "--export-only",
        action="store_true",
        help="Regenerate the Excel workbook from SQLite and exit.",
    )
    mode.add_argument(
        "--privacy-check",
        action="store_true",
        help="Poll Gmail and run only the local privacy gate (no Groq calls).",
    )
    mode.add_argument(
        "--once",
        action="store_true",
        help="Run a single synchronization and Excel export cycle, then exit.",
    )
    mode.add_argument(
        "--daemon",
        action="store_true",
        help="Run continuous APScheduler polling worker (default if no flag given).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    settings = Settings()
    secrets = (
        [settings.groq_api_key.get_secret_value()]
        if settings.groq_api_key is not None
        else []
    )
    logger = configure_logging(
        log_path=settings.log_path,
        log_level=settings.log_level,
        secret_values=secrets,
    )

    repo = JobTrackerRepository(settings.database_path)

    if args.init_db:
        repo.init_schema()
        logger.info("Initialized SQLite database at %s", settings.database_path)
        return 0

    if args.auth_gmail:
        try:
            gmail = GmailService(
                client_secrets_path=settings.google_client_secrets,
                token_path=settings.google_token,
            )
            token_path = gmail.authorize_interactive()
            logger.info("Gmail authorization complete. Token stored at %s", token_path)
            return 0
        except GmailAuthError as exc:
            logger.error("%s", exc)
            return 1

    if args.export_only:
        repo.init_schema()
        out = export_applications_to_excel(
            repo=repo,
            excel_path=settings.excel_path,
            timezone_name=settings.timezone,
        )
        logger.info("Exported Excel workbook to %s", out)
        return 0

    worker = JobTrackerWorker(settings=settings, repository=repo)

    if args.privacy_check:
        try:
            summary = worker.run_once(privacy_only=True)
            print(summary.model_dump_json(indent=2))
            return 0
        except GmailAuthError as exc:
            logger.error("%s", exc)
            return 1

    if args.once:
        try:
            summary = worker.run_once(privacy_only=False)
            print(summary.model_dump_json(indent=2))
            return 0
        except (
            GmailAuthError,
            ExternalProcessingDisabledError,
            MissingGroqCredentialsError,
        ) as exc:
            logger.error("%s", exc)
            return 1

    # Default / --daemon: independent APScheduler worker (never run inside Streamlit).
    scheduler = BlockingScheduler(timezone=ZoneInfo(settings.timezone))

    def scheduled_job() -> None:
        try:
            worker.run_once(privacy_only=False)
        except Exception as exc:
            logging.getLogger("job_tracker.worker").error(
                "Scheduled sync failed: %s", exc
            )

    scheduler.add_job(
        scheduled_job,
        trigger=IntervalTrigger(minutes=settings.poll_interval_minutes),
        id="gmail_job_tracker_poll",
        max_instances=1,
        coalesce=True,
        next_run_time=datetime.now(timezone.utc),
    )

    logger.info(
        "Starting worker scheduler (interval=%d min, tz=%s). Press Ctrl+C to stop.",
        settings.poll_interval_minutes,
        settings.timezone,
    )
    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        logger.info("Worker scheduler stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
