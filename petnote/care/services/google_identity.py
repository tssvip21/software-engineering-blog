"""Exchange and verify a Google identity token when its callback reaches the provider."""
import requests
from django.conf import settings
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2 import id_token

TOKEN_URL = "https://oauth2.googleapis.com/token"


class BoundedGoogleRequest(GoogleRequest):
    def __call__(self, *args, **kwargs):
        kwargs["timeout"] = min(float(kwargs.get("timeout", 10)), 10)
        return super().__call__(*args, **kwargs)


def verified_claims(code, verifier):
    try:
        response = requests.post(
            TOKEN_URL,
            data={"code": code, "client_id": settings.GOOGLE_CLIENT_ID,
                  "client_secret": settings.GOOGLE_CLIENT_SECRET, "redirect_uri": settings.GOOGLE_REDIRECT_URI,
                  "grant_type": "authorization_code", "code_verifier": verifier},
            timeout=(5, 15),
        )
        response.raise_for_status()
        token_response = response.json()
        if not isinstance(token_response, dict):
            raise ValueError("Invalid token response")
        encoded = token_response.get("id_token", "")
        if not isinstance(encoded, str) or not encoded or len(encoded) > 30000:
            raise ValueError("Missing identity token")
        return id_token.verify_oauth2_token(encoded, BoundedGoogleRequest(), settings.GOOGLE_CLIENT_ID)
    except (requests.RequestException, GoogleAuthError) as exc:
        raise ValueError("Google identity verification failed") from exc
