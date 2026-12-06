"""Service health and application error responses."""

from django.db import DatabaseError, InterfaceError, connection
from django.http import JsonResponse
from django.views.decorators.http import require_safe

from care.api.common import error as api_error
from care.views.common import error


@require_safe
def health(request):
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
    except (DatabaseError, InterfaceError):
        return JsonResponse({"status": "unavailable"}, status=503)
    return JsonResponse({"status": "ok"})


def csrf_failure(request, reason=""):
    if request.path_info.startswith("/api/v1/"):
        return api_error(403, "csrf_failed", "보안 확인이 만료됐어요. 새로고침해 주세요.")
    return error(request, "화면을 새로고침해 주세요", "화면이 오래 열려 있었어요. 새로고침한 뒤 다시 시도해 주세요.", 403)


def bad_request(request, exception=None):
    if request.path_info.startswith("/api/v1/"):
        return api_error(400, "bad_request", "요청 주소와 입력값을 확인해 주세요.")
    return error(request, "요청을 확인해 주세요", "입력한 주소나 값을 확인한 뒤 다시 시도해 주세요.", 400)


def permission_denied(request, exception=None):
    if request.path_info.startswith("/api/v1/"):
        return api_error(403, "permission_denied", "이 작업을 할 권한이 없어요.")
    return error(request, "이 작업을 할 수 없어요", "이 공간에 참여 중인지, 필요한 권한이 있는지 확인해 주세요.", 403)


def not_found(request, exception=None):
    if request.path_info.startswith("/api/v1/"):
        return api_error(404, "not_found", "요청한 자료를 찾을 수 없어요.")
    return error(request, "페이지를 찾지 못했어요", "주소가 바뀌었거나 참여하지 않은 공간일 수 있어요.", 404)


def server_error(request):
    if request.path_info.startswith("/api/v1/"):
        return api_error(500, "server_error", "요청을 완료하지 못했어요. 잠시 후 다시 확인해 주세요.")
    return error(request, "요청을 완료하지 못했어요", "잠시 후 다시 시도해 주세요. 저장됐는지는 전체 기록에서 볼 수 있어요.", 500)
