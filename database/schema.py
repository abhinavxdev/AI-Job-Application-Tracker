"""SQLite schema definition and connection helpers."""

from __future__ import annotations

import sqlite3
from pathlib import Path


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS applications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company TEXT NOT NULL,
    company_normalized TEXT NOT NULL,
    role TEXT NOT NULL,
    role_normalized TEXT NOT NULL,
    status TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'gmail',
    applied_at TEXT NOT NULL,
    last_updated_at TEXT NOT NULL,
    location TEXT,
    job_url TEXT,
    notes TEXT,
    needs_review INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_applications_company_norm
    ON applications (company_normalized);

CREATE INDEX IF NOT EXISTS idx_applications_status
    ON applications (status);

CREATE TABLE IF NOT EXISTS emails (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    gmail_message_id TEXT NOT NULL UNIQUE,
    thread_id TEXT,
    application_id INTEGER REFERENCES applications(id) ON DELETE SET NULL,
    sender TEXT,
    subject TEXT,
    received_at TEXT NOT NULL,
    internal_date_ms INTEGER NOT NULL DEFAULT 0,
    privacy_decision TEXT NOT NULL,
    privacy_reason TEXT,
    classification TEXT,
    extracted_status TEXT,
    confidence REAL,
    processing_state TEXT NOT NULL,
    error_message TEXT,
    raw_payload_json TEXT,
    processed_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_emails_thread_id
    ON emails (thread_id);

CREATE INDEX IF NOT EXISTS idx_emails_processing_state
    ON emails (processing_state);

CREATE TABLE IF NOT EXISTS status_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id INTEGER NOT NULL REFERENCES applications(id) ON DELETE CASCADE,
    email_id INTEGER REFERENCES emails(id) ON DELETE SET NULL,
    previous_status TEXT,
    new_status TEXT NOT NULL,
    changed_at TEXT NOT NULL,
    source TEXT NOT NULL,
    note TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_status_history_app_id
    ON status_history (application_id);

CREATE TABLE IF NOT EXISTS review_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email_id INTEGER NOT NULL UNIQUE REFERENCES emails(id) ON DELETE CASCADE,
    candidate_application_ids TEXT NOT NULL,
    proposed_company TEXT,
    proposed_role TEXT,
    proposed_status TEXT,
    reason TEXT NOT NULL,
    resolution TEXT NOT NULL DEFAULT 'pending',
    resolved_application_id INTEGER REFERENCES applications(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_review_queue_resolution
    ON review_queue (resolution);

CREATE TABLE IF NOT EXISTS sync_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def get_connection(db_path: Path) -> sqlite3.Connection:
    """Open a SQLite connection configured with WAL mode and foreign keys."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA journal_mode = WAL;")
    return conn


def initialize_database(db_path: Path) -> None:
    """Create tables and indexes idempotently if they do not exist."""
    conn = get_connection(db_path)
    try:
        with conn:
            conn.executescript(SCHEMA_SQL)
    finally:
        conn.close()
