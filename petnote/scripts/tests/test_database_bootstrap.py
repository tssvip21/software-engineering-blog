"""Database bootstrap rejects ambiguous or unsafe credentials before connecting."""
import importlib.util
import os
from pathlib import Path
import secrets
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "petnote_database_init", Path(__file__).resolve().parents[2] / "deploy/docker/init-db.py",
)
bootstrap = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bootstrap)


class DatabaseBootstrapTests(unittest.TestCase):
    def setUp(self):
        self.values = {
            "POSTGRES_USER": "petnote",
            "POSTGRES_APP_USER": "petnote_app",
            "POSTGRES_DB": "petnote",
            "POSTGRES_PASSWORD": secrets.token_urlsafe(32),
            "POSTGRES_APP_PASSWORD": secrets.token_urlsafe(32),
        }
        self.environment = patch.dict(os.environ, self.values, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def test_separate_credentials_are_retained(self):
        values = bootstrap.configuration()
        self.assertEqual(values["password"], self.values["POSTGRES_PASSWORD"])
        self.assertEqual(values["app_password"], self.values["POSTGRES_APP_PASSWORD"])

    def test_same_role_is_rejected_before_connecting(self):
        os.environ["POSTGRES_APP_USER"] = os.environ["POSTGRES_USER"]
        with self.assertRaises(bootstrap.BootstrapError):
            bootstrap.configuration()

    def test_equal_password_is_rejected(self):
        os.environ["POSTGRES_APP_PASSWORD"] = os.environ["POSTGRES_PASSWORD"]
        with self.assertRaises(bootstrap.BootstrapError):
            bootstrap.configuration()

    def test_missing_application_password_is_rejected(self):
        del os.environ["POSTGRES_APP_PASSWORD"]
        with self.assertRaises(bootstrap.BootstrapError):
            bootstrap.configuration()

    def test_identifier_syntax_and_length_are_checked(self):
        for value in ("bad-name", "role; SELECT 1", "a" * 64, ""):
            with self.subTest(value=value):
                os.environ["POSTGRES_APP_USER"] = value
                with self.assertRaises(bootstrap.BootstrapError):
                    bootstrap.configuration()

    def test_file_secret_is_supported_without_both_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "password"
            path.write_text(self.values["POSTGRES_APP_PASSWORD"], encoding="utf-8")
            os.environ["POSTGRES_APP_PASSWORD_FILE"] = str(path)
            with self.assertRaises(bootstrap.BootstrapError):
                bootstrap.configuration()
            del os.environ["POSTGRES_APP_PASSWORD"]
            self.assertEqual(bootstrap.configuration()["app_password"],
                             self.values["POSTGRES_APP_PASSWORD"])

    def test_error_message_does_not_echo_secret(self):
        os.environ["POSTGRES_APP_PASSWORD_FILE"] = "unused"
        with self.assertRaises(bootstrap.BootstrapError) as failure:
            bootstrap.configuration()
        for name in ("POSTGRES_PASSWORD", "POSTGRES_APP_PASSWORD"):
            self.assertNotIn(self.values[name], str(failure.exception))


if __name__ == "__main__":
    unittest.main()
