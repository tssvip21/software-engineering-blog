"""Production origin validation and credential-safe diagnostic logging."""
import io
import json
import logging
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile

from time import time
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from google.auth import crypt, jwt

from care.models import GoogleAccount

from config.logfilter import RedactQuery


class ProductionOriginContracts(SimpleTestCase):
    def load_settings(self, origin, *, debug=False, vercel=False, public_demo=False, hosts="example.invalid"):
        app = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory(prefix="petnote-settings-contract-") as directory:
            excluded = ("DJANGO_", "POSTGRES_", "GOOGLE_", "CARE_", "VERCEL", "DATABASE_URL", "AUTOMATIC_RECORD_")
            env = {key: value for key, value in os.environ.items() if not key.startswith(excluded)}
            env.update({
                "PYTHONUTF8": "1", "DJANGO_SECRET_KEY": secrets.token_urlsafe(64),
                "DJANGO_DEBUG": "1" if debug else "0", "DJANGO_ALLOWED_HOSTS": hosts,
                "APP_ORIGIN": origin, "CARE_DATA_DIR": directory,
            })
            if public_demo:
                env.update(CARE_DEMO_MODE="1", CARE_PUBLIC_DEMO="1")
            if vercel:
                env["VERCEL"] = "1"
                env["DATABASE_URL"] = (
                    "postgresql://synthetic:synthetic" + chr(64) + "localhost/synthetic?sslmode=require"
                )
            # The isolated source directory prevents a developer .env file from
            # replacing absent variables; only configuration modules are imported.
            isolated = Path(directory) / "source" / "config"
            isolated.mkdir(parents=True)
            for name in ("__init__.py", "settings.py", "database.py"):
                (isolated / name).write_bytes((app / "config" / name).read_bytes())
            statement = (
                "import json; import config.settings as s; "
                "print(json.dumps({'origin': s.APP_ORIGIN, 'secure_session': s.SESSION_COOKIE_SECURE, "
                "'secure_csrf': s.CSRF_COOKIE_SECURE, 'debug': s.DEBUG}))"
            )
            result = subprocess.run(
                [sys.executable, "-X", "utf8", "-c", statement],
                cwd=isolated.parent, env=env, capture_output=True, text=True, encoding="utf-8", timeout=15,
            )
            return result

    def test_production_rejects_non_origin_or_insecure_addresses_without_echoing_them(self):
        private = secrets.token_urlsafe(18)
        invalid = (
            "http://example.invalid",
            "https://user:" + private + chr(64) + "example.invalid",
            "https://example.invalid/callback",
            "https://example.invalid?token=" + private,
            "https://example.invalid#fragment",
            "https://other.invalid",
            "https://example.invalid:70000",
        )
        for address in invalid:
            with self.subTest(kind=invalid.index(address)):
                response = self.load_settings(address)
                self.assertNotEqual(response.returncode, 0, "Invalid production origin was accepted")
                self.assertNotIn(private, response.stderr, "Configuration error exposed a private value")

    def test_https_origin_and_loopback_tls_ports_preserve_secure_cookies(self):
        for address, hosts in (
            ("https://example.invalid", "example.invalid"),
            ("https://127.0.0.1:18443", "127.0.0.1"),
            ("https://care.example.invalid", ".example.invalid"),
        ):
            with self.subTest(kind=hosts):
                response = self.load_settings(address, hosts=hosts)
                self.assertEqual(response.returncode, 0, "Valid HTTPS configuration was rejected")
                self.assertEqual(json.loads(response.stdout), {
                    "origin": address, "secure_session": True, "secure_csrf": True, "debug": False,
                })

    def test_development_http_and_isolated_public_demo_still_load(self):
        local = self.load_settings("http://127.0.0.1:8000", debug=True, hosts="127.0.0.1")
        self.assertEqual(local.returncode, 0)
        self.assertFalse(json.loads(local.stdout)["secure_session"])
        demo = self.load_settings("https://example.invalid", public_demo=True)
        self.assertEqual(demo.returncode, 0)
        self.assertTrue(json.loads(demo.stdout)["secure_session"])

    def test_vercel_keeps_canonical_host_and_port_restrictions(self):
        for address, accepted in (
            ("https://example.invalid", True),
            ("http://example.invalid", False),
            ("https://example.invalid:18443", False),
            ("https://other.invalid", False),
        ):
            response = self.load_settings(address, vercel=True)
            self.assertEqual(response.returncode == 0, accepted)


class DiagnosticPrivacyContracts(SimpleTestCase):
    def capture(self, message, *, exception=False, stack_info=None):
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.addFilter(RedactQuery())
        logger = logging.Logger("isolated_diagnostic_contract")
        logger.addHandler(handler)
        if exception:
            try:
                try:
                    raise ValueError(message)
                except ValueError as cause:
                    raise RuntimeError("Upstream request failed") from cause
            except RuntimeError:
                logger.exception("Request could not be completed")
        elif stack_info is not None:
            record = logging.LogRecord(logger.name, logging.WARNING, __file__, 1, message, (), None)
            record.stack_info = stack_info
            logger.handle(record)
        else:
            logger.warning("%s", message)
        return stream.getvalue()

    def test_care_search_and_session_diagnostics_are_redacted(self):
        from config.logfilter import redact_diagnostic
        sample = secrets.token_urlsafe(32)
        for message in (f"GET /records/?q={sample}&page=2", f"/join/#{sample}",
                        f"X-CSRFToken: {sample}", f"Cookie: unrelated=1; synthetic={sample}",
                        f"Set-Cookie: synthetic={sample}; HttpOnly"):
            with self.subTest(kind=message.split(":")[0][:7]):
                self.assertNotIn(sample, redact_diagnostic(message))
        self.assertIn("page=2", redact_diagnostic(f"/records/?q={sample}&page=2"))

    def test_encoded_sensitive_query_keys_are_hidden_and_non_sensitive_fields_remain(self):
        private = secrets.token_urlsafe(18)
        query = (
            "?%63ode=" + private + "&%73tate=" + private
            + "&access_token=" + private + "&client_secret=" + private
            + "&page=2&layout=mobile"
        )
        output = self.capture("GET /auth/google/callback/" + query)
        self.assertNotIn(private, output, "A sensitive query value reached the log")
        self.assertIn("page=2&layout=mobile", output)
        self.assertIn("/auth/google/callback/", output)

    def test_exception_chain_and_stack_are_filtered_without_losing_the_failure_location(self):
        private = secrets.token_urlsafe(18)
        message = "Upstream /callback/?code=" + private + "&page=2"
        output = self.capture(message, exception=True)
        self.assertNotIn(private, output, "An exception exposed a sensitive query value")
        self.assertIn("RuntimeError", output)
        self.assertIn("ValueError", output)
        self.assertIn("Upstream request failed", output)
        self.assertIn("page=2", output)
        stack = self.capture("Request failed", stack_info="Stack request /callback/?token=" + private)
        self.assertNotIn(private, stack, "Stack information exposed a sensitive query value")
        self.assertIn("Stack request", stack)

    def test_connection_and_authorization_values_are_filtered_without_hiding_the_service(self):
        private = secrets.token_urlsafe(18)
        address = "postgresql://synthetic:" + private + chr(64) + "db.invalid:5432/service"
        output = self.capture("Connection failed for " + address + " Authorization: Bearer " + private)
        self.assertNotIn(private, output, "A connection or authorization value reached the log")
        self.assertIn("db.invalid:5432/service", output)
        self.assertIn("Connection failed", output)
        self.assertIn("Authorization: Bearer", output)


@override_settings(
    SECURE_SSL_REDIRECT=False, GOOGLE_CONFIGURED=True,
    GOOGLE_CLIENT_ID="release-contract.apps.googleusercontent.com",
)
class SignedIdentityContracts(TestCase):
    """Exercise the installed verifier; only provider HTTP is substituted."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        private = key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        public = key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        cls.signer = crypt.RSASigner.from_string(private, key_id="release-key")
        cls.certificates = json.dumps({"release-key": public.decode("ascii")}).encode("ascii")

    def callback(self, changes=None, *, damage_signature=False):
        moment = int(time())
        state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        claims = {
            "iss": "https://accounts.google.com", "sub": "synthetic-release-subject",
            "aud": "release-contract.apps.googleusercontent.com",
            "iat": moment - 10, "exp": moment + 120, "nonce": nonce,
            "email_verified": True,
        }
        claims.update(changes or {})
        encoded = jwt.encode(self.signer, claims).decode("ascii")
        if damage_signature:
            header, body, signature = encoded.split(".")
            signature = ("A" if signature[0] != "A" else "B") + signature[1:]
            encoded = ".".join((header, body, signature))
        session = self.client.session
        session["google_login"] = {
            "state": state, "nonce": nonce, "verifier": secrets.token_urlsafe(64), "created": time(),
        }
        session.save()
        previous_session = session.session_key

        def certificates(url, **kwargs):
            if url != "https://www.googleapis.com/oauth2/v1/certs":
                raise ValueError("Unexpected certificate target")
            return SimpleNamespace(status=200, data=self.certificates)

        provider = SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"id_token": encoded})
        with patch("care.services.google_identity.requests.post", return_value=provider), \
                patch("care.services.google_identity.BoundedGoogleRequest", return_value=certificates), \
                override_settings(GOOGLE_CLIENT_SECRET=secrets.token_urlsafe(32)):
            response = self.client.get(reverse("google_callback"), {
                "state": state, "code": secrets.token_urlsafe(32),
            })
        return response, previous_session

    def test_valid_signed_identity_creates_one_account_and_rotates_the_session(self):
        response, previous_session = self.callback()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(GoogleAccount.objects.count(), 1)
        self.assertEqual(get_user_model().objects.count(), 1)
        self.assertIn("_auth_user_id", self.client.session)
        self.assertNotEqual(previous_session, self.client.session.session_key)
        self.assertNotIn("google_login", self.client.session)

    def test_tampered_signature_never_creates_an_account_or_login(self):
        response, _ = self.callback(damage_signature=True)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(GoogleAccount.objects.exists())
        self.assertFalse(get_user_model().objects.exists())
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_signed_but_invalid_identity_claims_are_rejected(self):
        moment = int(time())
        cases = (
            {"aud": "different-client"},
            {"iss": "https://untrusted.invalid"},
            {"iat": moment - 120, "exp": moment - 60},
            {"iat": moment + 120},
            {"nonce": "different-nonce"},
            {"azp": "different-authorized-party"},
            {"email_verified": False},
            {"sub": ""},
        )
        for index, claims in enumerate(cases):
            with self.subTest(case=index):
                response, _ = self.callback(claims)
                self.assertEqual(response.status_code, 400)
                self.assertFalse(GoogleAccount.objects.exists())
                self.assertFalse(get_user_model().objects.exists())
                self.assertNotIn("_auth_user_id", self.client.session)
