"""Start and end an anonymous trial; see care.trial.lifecycle for the rules."""
import logging

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, logout
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from care import services
from care.trial import lifecycle

logger = logging.getLogger(__name__)
GUEST_SESSION = "guest_identity"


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
        return _no_store(redirect("home"))
    login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    request.session.set_expiry(user.trial.expires_at)
    return _no_store(redirect(spaces))


def end(request):
    trial = lifecycle.trial_of(request.user)
    if trial is None:
        return _no_store(redirect("home"))
    if request.method != "POST" or request.POST.get("confirm") != "1":
        # Without script the confirmation is a page instead of a dialog.
        return _no_store(render(request, "care/trial_end.html", {"title": "체험 종료", "trial_account": trial}))
    logout(request)
    try:
        lifecycle.purge(trial)
    except Exception:
        # The expiry cleanup removes it later; the session is already closed.
        logger.exception("Ending a trial could not remove its data")
    lifecycle.purge_expired(limit=2)
    messages.info(request, "체험을 종료하고 체험 데이터를 삭제했어요.")
    return _no_store(redirect("home"))
