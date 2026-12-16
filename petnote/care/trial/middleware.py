"""Keep trial accounts inside their own rooms and close them when they expire."""
from django.contrib import messages
from django.contrib.auth import logout
from django.shortcuts import redirect
from django.urls import reverse

from care.api.common import error
from care.trial import lifecycle

# Sharing, account and data-transfer features; everything else stays inside the trial's own rooms.
BLOCKED = frozenset({
    "invitation_create", "invitation_revoke", "join", "join_preview", "join_confirm",
    "member_change", "account_transfer", "account_manage", "account_close", "account_restore",
    "google_start", "google_callback", "data_portability", "data_backup", "data_restore", "data_csv",
    "demo_login", "public_demo_enter",
    "api_v1:invitations", "api_v1:invitation-revoke", "api_v1:member-role",
    "api_v1:join-preview", "api_v1:join",
})
# Reading is allowed; changing roles or removing people is not.
BLOCKED_WRITES = frozenset({"member_panel"})
# Signing out would strand the data; the trial ends only through its confirmation.
SIGN_OUT = frozenset({"logout", "api_v1:logout"})
# Probes and the scheduler must work without reading sessions or accounts.
UNCHECKED = frozenset({"health", "scheduled_automatic_records"})
MESSAGE = "체험 계정에서는 사용할 수 없는 기능이에요."
DETAIL = "초대·참여, 계정 연동과 변경, 백업처럼 다른 계정이나 외부와 이어지는 기능은 체험에서 제외했어요."


class TrialMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        match = request.resolver_match
        name = match.view_name if match else ""
        if name in UNCHECKED:
            return None
        trial = lifecycle.trial_of(getattr(request, "user", None))
        if trial is None:
            return None
        api = name.startswith("api_v1:")
        if lifecycle.expired(trial):
            logout(request)
            removed = lifecycle.finish(trial)
            if api:
                return error(401, "trial_expired", "체험 시간이 끝났어요.")
            notice = ("체험 시간이 끝나 체험 데이터를 삭제했어요." if removed else
                      "체험 시간이 끝났지만 체험 데이터 삭제를 확인하지 못했어요. 자동 정리 때 다시 시도해요.")
            # An expired form is a rejected write, not a successful redirect to the start page.
            if request.method == "POST" and (
                request.headers.get("X-Taily-Dialog") == "1" or
                (request.headers.get("X-Requested-With") == "fetch" and
                 request.headers.get("X-Petnote-Response") == "redirect-json")
            ):
                return error(401, "trial_expired", notice)
            messages.add_message(request, messages.INFO if removed else messages.WARNING, notice)
            return redirect("home")
        if name in BLOCKED or (name in BLOCKED_WRITES and request.method not in ("GET", "HEAD")):
            if api:
                return error(403, "trial_restricted", MESSAGE)
            from care.views.common import error as page_error
            return page_error(request, "체험 계정에서는 사용할 수 없어요", DETAIL, 403)
        if name in SIGN_OUT:
            if api:
                return error(403, "trial_restricted", "체험은 ‘체험 종료’로 끝낼 수 있어요.")
            messages.info(request, "체험을 끝내려면 ‘체험 종료’를 눌러 주세요.")
            return redirect(reverse("home") + "#spaces")
        return None
