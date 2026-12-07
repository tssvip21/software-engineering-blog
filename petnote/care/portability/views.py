from datetime import date, timedelta

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, OperationalError
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from care import services
from care.modules import MODULES
from care.views.common import error
from . import archive
from .csv_export import records_csv
from .recovery import recover


def require_login(request):
    if not request.user.is_authenticated:
        raise PermissionDenied("로그인한 뒤 데이터 관리를 사용할 수 있어요.")


def attachment(body, content_type, filename):
    response = HttpResponse(body, content_type=content_type)
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["X-Content-Type-Options"] = "nosniff"
    return response


def problem(request, exc):
    if isinstance(exc, ValidationError):
        return error(request, "자료를 확인해 주세요", " ".join(exc.messages),
                     status=409 if isinstance(exc, services.Conflict) else 400)
    return error(request, "지금 처리할 수 없어요", "잠시 후 같은 요청을 다시 시도해 주세요.", status=503)


@never_cache
@require_GET
def data_page(request, room_id):
    require_login(request)
    room, member = services.get_room(request, room_id)
    today = services.local_date(room)
    return render(request, "care/portability/data.html", {
        "room": room, "member": member, "title": "데이터 관리", "active_tab": "records",
        "start": (today - timedelta(days=29)).isoformat(), "end": today.isoformat(),
        "modules": [(k, MODULES[k].name) for k in services.visible_modules(member)]})


@never_cache
@require_GET
def csv_file(request, room_id):
    require_login(request)
    _, member = services.get_room(request, room_id, navigation=False)
    if not services.rate_limit(request, "data-csv", 15):
        return error(request, "조금 뒤 다시 시도해 주세요", "다운로드 요청이 많아요.", 429)
    try:
        start = date.fromisoformat(request.GET.get("start", ""))
        end = date.fromisoformat(request.GET.get("end", ""))
        result = records_csv(member, start, end, request.GET.get("module", ""))
    except (ValueError, OverflowError):
        return problem(request, ValidationError("시작일과 종료일을 입력해 주세요."))
    except (ValidationError, OperationalError) as exc:
        return problem(request, exc)
    return attachment(result, "text/csv; charset=utf-8", f"petnote-records-{start}-{end}.csv")


@never_cache
@require_GET
def backup_file(request, room_id):
    require_login(request)
    _, member = services.get_room(request, room_id, navigation=False)
    if not services.rate_limit(request, "data-backup", 6):
        return error(request, "조금 뒤 다시 시도해 주세요", "백업 요청이 많아요.", 429)
    try:
        result = archive.download(member)
    except (ValidationError, OperationalError) as exc:
        return problem(request, exc)
    return attachment(result, "application/json; charset=utf-8", "petnote-backup-v1.json")


@never_cache
@require_http_methods(["GET", "POST"])
def restore_file(request):
    require_login(request)
    if settings.PUBLIC_DEMO:
        raise PermissionDenied("공개 시연에서는 준비된 공간만 사용할 수 있어요.")
    ctx = {"title": "백업 복원", "limit_mib": archive.MAX_BYTES // 1048576}
    if request.method == "POST":
        if not services.rate_limit(request, "data-restore", 15):
            return error(request, "조금 뒤 다시 시도해 주세요", "파일 처리 요청이 많아요.", 429)
        try:
            data, checksum = archive.parse_upload(request.FILES.get("backup"))
            if request.POST.get("step") == "preview":
                ctx.update(proof=archive.preview_proof(request.user, checksum), name=data["room"]["name"],
                           records=len(data["tables"]["records"]), routines=len(data["tables"]["routines"]),
                           products=len(data["tables"]["products"]))
            elif request.POST.get("step") == "apply" and request.POST.get("confirm") == "yes":
                room, created = archive.restore(request.user, data, checksum, request.POST.get("proof", ""))
                messages.success(request, "새 공간으로 복원했어요." if created else "이미 복원한 공간을 열었어요.")
                return redirect("data_portability", room.pk)
            else:
                raise ValidationError("미리보기와 새 공간 복원 확인이 필요해요.")
        except (ValidationError, IntegrityError, OperationalError) as exc:
            return problem(request, exc)
    return render(request, "care/portability/restore.html", ctx)


@never_cache
@require_POST
def recover_record(request, room_id, activity_id):
    _, member = services.get_room(request, room_id, navigation=False)
    try:
        if request.POST.get("confirm") != "yes":
            raise ValidationError("복원할 내용을 확인해 주세요.")
        recover(member, activity_id, int(request.POST.get("version", "")))
    except ValueError:
        return problem(request, ValidationError("기록 버전을 확인해 주세요."))
    except (OperationalError, ValidationError) as exc:
        return problem(request, exc)
    messages.success(request, "취소했던 기록을 복원했어요.")
    return redirect("record_detail", room_id, activity_id)
