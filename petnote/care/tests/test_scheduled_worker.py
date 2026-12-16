"""An external scheduler may run records; ordinary requests cannot impersonate it."""
from unittest.mock import patch

from django.db import OperationalError
from django.test import Client, SimpleTestCase, override_settings
from django.urls import reverse

from .test_functional import CareCase


@override_settings(AUTOMATIC_RECORD_CRON_SECRET="scheduler-test-value-" * 3)
class ScheduledEndpointTests(SimpleTestCase):
    def setUp(self):
        self.client = Client(enforce_csrf_checks=True)
        self.url = reverse("scheduled_automatic_records")
        self.authorization = "Bearer " + "scheduler-test-value-" * 3
        # Trial cleanup shares this request; its own tests use a database.
        cleanup = patch("care.views.scheduled.purge_expired", return_value=0)
        self.cleanup = cleanup.start()
        self.addCleanup(cleanup.stop)

    def test_no_cookie_or_csrf_needed_for_authenticated_scheduler(self):
        with patch("care.views.scheduled.run_cycle", return_value={"created": 2, "errors": 0}) as cycle:
            response = self.client.post(self.url, HTTP_AUTHORIZATION=self.authorization)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok", "created": 2, "errors": 0, "trials_removed": 0})
        cycle.assert_called_once_with(budget_seconds=40, max_days=31)
        self.cleanup.assert_called_once_with(limit=20)
        self.assertEqual(response["Cache-Control"], "no-store, private")

    def test_missing_wrong_and_non_ascii_authorization_never_run(self):
        with patch("care.views.scheduled.run_cycle") as cycle:
            for value in ("", "Bearer wrong", "Basic placeholder", "Bearer 비밀"):
                with self.subTest(value=value):
                    self.assertEqual(self.client.post(self.url, HTTP_AUTHORIZATION=value).status_code, 403)
        cycle.assert_not_called()

    def test_get_and_head_cannot_trigger_work(self):
        with patch("care.views.scheduled.run_cycle") as cycle:
            for method in (self.client.get, self.client.head):
                self.assertEqual(method(self.url, HTTP_AUTHORIZATION=self.authorization).status_code, 405)
        cycle.assert_not_called()
        self.cleanup.assert_not_called()

    def test_unconfigured_or_short_credential_disables_endpoint(self):
        with patch("care.views.scheduled.run_cycle") as cycle:
            for secret in ("", "short"):
                with self.subTest(secret=secret), override_settings(AUTOMATIC_RECORD_CRON_SECRET=secret):
                    self.assertEqual(self.client.post(self.url).status_code, 503)
        cycle.assert_not_called()

    def test_worker_database_error_is_retryable_without_diagnostics(self):
        with patch("care.views.scheduled.run_cycle", side_effect=OperationalError("private diagnostic")):
            response = self.client.post(self.url, HTTP_AUTHORIZATION=self.authorization)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"status": "unavailable"})
        self.assertNotContains(response, "private diagnostic", status_code=503)

    def test_partial_failure_returns_retry_status(self):
        with patch("care.views.scheduled.run_cycle", return_value={"created": 1, "errors": 1}):
            response = self.client.post(self.url, HTTP_AUTHORIZATION=self.authorization)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["status"], "retry")


class OverviewDateBoundaryTests(CareCase):
    def test_unsupported_dates_return_validation_instead_of_server_error(self):
        url = reverse("overview", args=[self.room.pk])
        for end in ("0001-01-01", "1969-12-31", "9999-12-31", "invalid"):
            with self.subTest(end=end):
                self.assertEqual(self.client.get(url, {"end": end}).status_code, 400)
