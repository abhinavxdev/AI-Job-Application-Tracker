"""Unit tests for the Stage 1 settings contract."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError

from config.env_store import update_env_file
from config.settings import PROJECT_ROOT, Settings
from services.gmail_service import validate_client_secrets_json


class SettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        # Isolate tests from the operator's environment and private .env file.
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)

    def settings(self, **overrides: object) -> Settings:
        return Settings(_env_file=None, **overrides)

    def test_defaults_and_relative_paths(self) -> None:
        settings = self.settings()
        self.assertEqual(settings.poll_interval_minutes, 5)
        self.assertEqual(settings.database_path, PROJECT_ROOT / "data/job_tracker.sqlite3")
        self.assertEqual(settings.timezone, "Asia/Kolkata")
        self.assertIsNone(settings.groq_api_key)

    def test_absolute_path_remains_absolute(self) -> None:
        path = Path(tempfile.gettempdir()).resolve() / "tracker-test.sqlite3"
        self.assertEqual(self.settings(database_path=path).database_path, path)

    def test_environment_override(self) -> None:
        with patch.dict(os.environ, {"JOB_TRACKER_POLL_INTERVAL_MINUTES": "12"}):
            self.assertEqual(self.settings().poll_interval_minutes, 12)

    def test_empty_api_key_and_secret_representation(self) -> None:
        self.assertIsNone(self.settings(groq_api_key="").groq_api_key)
        settings = self.settings(groq_api_key="super-secret-test-key")
        self.assertNotIn("super-secret-test-key", repr(settings))

    def test_invalid_values_are_rejected(self) -> None:
        for overrides in (
            {"poll_interval_minutes": 0},
            {"initial_lookback_days": -1},
            {"timezone": "Invalid/Timezone"},
            {"log_level": "VERBOSE"},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(ValidationError):
                self.settings(**overrides)

    def test_update_env_file_preserves_comments_and_updates_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            env_path = Path(tmpdir) / ".env"
            template_path = Path(tmpdir) / ".env.example"
            template_path.write_text(
                "# Comment\nJOB_TRACKER_ENABLE_EXTERNAL_LLM=false\nJOB_TRACKER_TIMEZONE=UTC\n",
                encoding="utf-8",
            )
            update_env_file(
                env_path,
                {
                    "JOB_TRACKER_ENABLE_EXTERNAL_LLM": "true",
                    "JOB_TRACKER_GROQ_MODEL": "llama-3.3-70b-versatile",
                },
                template_path=template_path,
            )
            text = env_path.read_text(encoding="utf-8")
            self.assertIn("# Comment", text)
            self.assertIn("JOB_TRACKER_ENABLE_EXTERNAL_LLM=true", text)
            self.assertIn("JOB_TRACKER_TIMEZONE=UTC", text)
            self.assertIn("JOB_TRACKER_GROQ_MODEL=llama-3.3-70b-versatile", text)

    def test_validate_client_secrets_json(self) -> None:
        valid = b'{"installed":{"client_id":"abc","client_secret":"xyz"}}'
        parsed = validate_client_secrets_json(valid)
        self.assertIn("installed", parsed)
        with self.assertRaises(ValueError):
            validate_client_secrets_json(b'{"not_oauth": true}')


if __name__ == "__main__":
    unittest.main()
