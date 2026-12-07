"""A verified sign-in and a concurrent account closure share the user lock."""

import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.db import connection, connections
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse

from care.models import GoogleAccount
from care.services import accounts
from care.views import auth


@override_settings(GOOGLE_CONFIGURED=True)
class AccountLoginRaceTests(TransactionTestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="synthetic_login_race")
        GoogleAccount.objects.create(user=self.user, subject="synthetic-login-race")
        self.client = Client(raise_request_exception=False)
        self.verified_at = time.time()
        session = self.client.session
        session["google_login"] = {
            "state": "synthetic-state", "nonce": "synthetic-nonce",
            "verifier": "synthetic-verifier", "created": self.verified_at,
        }
        session.save()

    def callback(self):
        claims = {"sub": "synthetic-login-race", "email_verified": True, "iss": "https://accounts.google.com",
                  "nonce": "synthetic-nonce", "iat": self.verified_at - 1, "exp": self.verified_at + 300}
        with patch("care.services.google_identity.verified_claims", return_value=claims):
            return self.client.get(reverse("google_callback"), {"state": "synthetic-state", "code": "synthetic"})

    def close(self):
        accounts.close_account(self.user, accounts.impact_signature([]), "계정 탈퇴")

    def assert_closed(self):
        self.assertFalse(get_user_model().objects.filter(username="synthetic_login_race").exists())
        self.assertFalse(GoogleAccount.objects.filter(subject="synthetic-login-race").exists())
        self.assertFalse(any(session.get_decoded().get("_auth_user_id") for session in Session.objects.all()))

    def test_previously_read_user_is_revalidated_before_login(self):
        stale = get_user_model().objects.get(pk=self.user.pk)
        self.close()
        with patch("care.views.auth.account_for_claims", return_value=stale):
            self.assertEqual(self.callback().status_code, 409)
        self.assert_closed()

    def test_concurrent_closure_between_claim_lookup_and_session_creation(self):
        if connection.vendor != "postgresql":
            self.skipTest("Uses independent PostgreSQL connections.")
        lookup_finished, closure_finished = Event(), Event()
        identity = auth.account_for_claims

        def after_lookup(claims):
            user = identity(claims)
            lookup_finished.set()
            if not closure_finished.wait(10):
                raise AssertionError("Timed out waiting for closure.")
            return user

        def sign_in():
            try:
                with patch("care.views.auth.account_for_claims", side_effect=after_lookup):
                    return self.callback().status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(sign_in)
            try:
                self.assertTrue(lookup_finished.wait(10))
                self.close()
            finally:
                closure_finished.set()
            self.assertEqual(result.result(timeout=10), 409)
        self.assert_closed()

    def test_concurrent_closure_after_login_locks_the_user_removes_new_session(self):
        if connection.vendor != "postgresql":
            self.skipTest("Uses independent PostgreSQL connections.")
        login_started, closure_started = Event(), Event()
        authenticate, lock = auth.login, accounts.lock_user

        def finish_login(*args, **kwargs):
            login_started.set()
            if not closure_started.wait(10):
                raise AssertionError("Timed out waiting for pending closure.")
            return authenticate(*args, **kwargs)

        def close_after_login():
            try:
                if not login_started.wait(10):
                    raise AssertionError("Timed out waiting for locked login.")
                def mark_lock(user):
                    closure_started.set()
                    return lock(user)
                with patch("care.services.accounts.lock_user", side_effect=mark_lock):
                    self.close()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            closed = pool.submit(close_after_login)
            with patch("care.views.auth.login", side_effect=finish_login):
                response = self.callback()
            closed.result(timeout=10)
        # Session middleware can detect closure while writing the rotated cookie.
        self.assertIn(response.status_code, (302, 400))
        self.assert_closed()
