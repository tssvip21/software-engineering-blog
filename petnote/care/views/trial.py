"""Start and end an anonymous trial; see care.trial.lifecycle for the rules."""
import logging
import uuid

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, logout
from django.core.exceptions import PermissionDenied
from django.db import OperationalError
from django.middleware.csrf import get_token, rotate_token
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.crypto import salted_hmac
from django.views.decorators.http import require_POST

from care import services
from care.trial import lifecycle

logger = logging.getLogger(__name__)
GUEST_SESSION = "guest_identity"
ATTEMPT_COOKIE = "care_trial_attempt"


def entry_token(request):
    """Give open tabs the same pending request ID, never an account credential."""
    if not settings.TRIAL_ENABLED or request.user.is_authenticated or request.session.get(GUEST_SESSION):
        return ""
    try:
        return str(uuid.UUID(request.COOKIES.get(ATTEMPT_COOKIE, "")))
    except ValueError:
        # The introduction may be open longer than the hint cookie lives.
        # Recover the same opaque ID even if the first reply is lost. Login
        # rotates the browser secret; the retry deadline is checked in start().
        get_token(request)
        secret = request.META.get("CSRF_COOKIE")
        if not secret:
            return str(uuid.uuid4())
        digest = salted_hmac("care.trial.entry", secret, algorithm="sha256").digest()
        return str(uuid.UUID(bytes=digest[:16], version=4))


def remember_entry(request, response, token):
    if token:
        _no_store(response)
        if token != request.COOKIES.get(ATTEMPT_COOKIE):
            response.set_cookie(ATTEMPT_COOKIE, token, max_age=int(lifecycle.REJOIN_WINDOW.total_seconds()),
                                secure=settings.SESSION_COOKIE_SECURE, httponly=True, samesite="Lax")
    return response


def _no_store(response):
    response["Cache-Control"] = "no-store"
    return response


@require_POST
def start(request):
    if not settings.TRIAL_ENABLED:
        raise PermissionDenied("지금은 체험하기를 사용할 수 없어요.")
    spaces = reverse("home") + "#spaces"
    if request.user.is_authenticated:
        if not lifecycle.is_trial(request.user):
            messages.info(request, "이미 로그인되어 있어요. 체험하려면 로그아웃한 뒤 다시 시도해 주세요.")
        return _no_store(redirect(spaces))
    if request.session.get(GUEST_SESSION):
        # Ending a trial clears the session; an invited member would lose access to their room.
        messages.info(request, "초대로 참여한 상태에서는 체험을 시작할 수 없어요. 다른 브라우저나 시크릿 창에서 시도해 주세요.")
        return _no_store(redirect(spaces))
    if not services.rate_limit(request, "trial-start", 40, 600):
        messages.info(request, "체험 요청이 많아요. 잠시 후 다시 시도해 주세요.")
        return _no_store(redirect("home"))
    key = lifecycle.request_key(request.POST.get("token", ""), request.COOKIES.get(settings.CSRF_COOKIE_NAME, ""))
    try:
        user = lifecycle.start(key)
    except lifecycle.TrialUnavailable as problem:
        messages.info(request, str(problem))
        response = _no_store(redirect("home"))
        if isinstance(problem, lifecycle.RetryExpired):
            # Require an explicit new start, never an extension of the old one.
            rotate_token(request)
            response.delete_cookie(ATTEMPT_COOKIE, samesite="Lax")
        return response
    except OperationalError:
        logger.warning("Trial start interrupted by a temporary database error.")
        messages.warning(request, "체험 준비를 확인하지 못했어요. 잠시 후 체험하기를 다시 눌러 주세요.")
        return _no_store(redirect("home"))
    login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    request.session.set_expiry(user.trial.expires_at)
    response = _no_store(redirect(spaces))
    response.delete_cookie(ATTEMPT_COOKIE, samesite="Lax")
    return response


def end(request):
    trial = lifecycle.trial_of(request.user)
    if trial is None:
        return _no_store(redirect("home"))
    if request.method != "POST" or request.POST.get("confirm") != "1":
        # Without script the confirmation is a page instead of a dialog.
        return _no_store(render(request, "care/public/trial_end.html", {"title": "체험 종료", "trial_account": trial}))
    logout(request)
    if lifecycle.finish(trial):
        messages.info(request, "체험을 종료하고 체험 데이터를 삭제했어요.")
        lifecycle.purge_expired(limit=2)
    else:
        messages.warning(request, "체험을 종료했지만 체험 데이터 삭제를 확인하지 못했어요. 자동 정리 때 다시 시도해요.")
    return _no_store(redirect("home"))
