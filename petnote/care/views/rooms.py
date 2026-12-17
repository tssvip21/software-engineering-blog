"""Space registration, module settings and lifecycle requests."""

import json
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import OperationalError
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import (
    require_GET,
    require_http_methods,
    require_POST,
    require_safe,
)

from care import services
from care.json_inputs import load_json
from care.modules import MODULES
from care.services.organization import browse_context
from care.views.common import add_form_error, error
from care.views.trial import entry_token, remember_entry
from care.services.configuration import config_state


@require_safe
def home(request):
    memberships = services.request_memberships(request)
    token = entry_token(request)
    response = render(request, "care/public/cover.html", {"memberships": memberships, "trial_start_token": token})
    return remember_entry(request, response, token)


@require_http_methods(["GET", "POST"])
def room_new(request):
    if settings.PUBLIC_DEMO:
        raise PermissionDenied("공개 시연에서는 준비된 세 공간만 쓸 수 있어요.")
    if not request.user.is_authenticated:
        messages.info(request, "반려동물을 등록하려면 구글 계정으로 로그인해 주세요.")
        return redirect("home")
    from care.services.profiles import PetProfileForm, register_pet
    form = PetProfileForm(request.POST if request.method == "POST" else None)
    form.fields["request_token"].required=False
    status = 200
    if request.method == "POST" and form.is_valid():
        try:
            room = register_pet(request, form)
            if room is None:
                return error(request, "잠시 후 다시 시도해 주세요", "요청이 많아요. 잠시 후 다시 시도해 주세요.", 429)
            messages.success(request, "반려동물을 등록했어요. 첫 기록을 남겨 보세요.")
            return redirect("today", room_id=room.pk)
        except ValidationError as exc:
            add_form_error(form, exc)
            status = 409 if isinstance(exc, services.Conflict) else 422
        except OperationalError:
            form.add_error(None, "지금은 등록 결과를 확인할 수 없어요. 같은 내용으로 다시 시도해 주세요.")
            status = 503
    elif request.method == "POST":
        status = 422
    return render(request, "care/space/new_pet.html", {"form": form, "title": "반려동물 등록", "pet_form": True, "form_action":request.get_full_path(), "submit_label": "등록하기", "back_url": reverse("home")}, status=status)


@require_http_methods(["GET", "POST"])
def module_settings(request, room_id):
    room, member = services.get_room(request, room_id)
    services.require_manager(member)
    problem, status = "", 200
    if request.method == "POST":
        try:
            enabled = request.POST.getlist("enabled")
            order = load_json(request.POST.get("order", "[]"))
            version = int(request.POST.get("version", "0"))
            services.update_modules(member, enabled, order, version, request.POST.getlist("pinned") if "pin_config" in request.POST else None)
            messages.success(request, "사용할 항목을 저장했어요.")
            return redirect("modules", room_id=room.pk)
        except (ValueError, TypeError, ValidationError) as exc:
            problem = " ".join(exc.messages) if isinstance(exc, ValidationError) else "선택한 항목을 다시 확인해 주세요."
            status = 409 if isinstance(exc, services.Conflict) else 400
    settings_rows = list(room.module_settings.all())
    from care.modules import SELECTABLE_MODULES
    rows = [{"spec": MODULES[s.key], "enabled": s.enabled, "pinned": s.pinned} for s in settings_rows if s.key in SELECTABLE_MODULES]
    return render(request, "care/modules/module_settings.html", {"title": "항목 설정", "rows": rows, "config_state": config_state(room), "chosen": [r for r in rows if r["enabled"]], "order_json": json.dumps([s.key for s in settings_rows]),
                  "problem": problem, "active_tab": "modules", **browse_context(member)}, status=status)


@require_GET
def room_state(request, room_id):
    room, member = services.get_room(request, room_id, navigation=False)
    now = timezone.now()
    return JsonResponse({"revision": room.revision}, headers={"X-Petnote-Access": member.navigation_context,
                                                            "X-Petnote-Dismissal": str(member.last_dismissal or 0),
                                                            "X-Petnote-Day": now.astimezone(ZoneInfo(room.timezone)).date().isoformat(),
                                                            "X-Petnote-Zone": room.timezone,
                                                            "X-Petnote-Time": str(int(now.timestamp()))})


@require_POST
def room_archive(request, room_id):
    room, member = services.get_room(request, room_id)
    try:
        services.archive_room(member, request.POST.get("confirmation", ""))
    except ValidationError as exc:
        return error(request, "이름을 확인해 주세요", " ".join(exc.messages), 400)
    messages.success(request, "공간을 보관했어요.")
    return redirect("home")


@require_POST
def room_delete(request, room_id):
    room, member = services.get_room(request, room_id)
    try:
        services.delete_room(member, request.POST.get("confirmation", ""))
    except ValidationError as exc:
        return error(request, "삭제 확인 문구를 확인해 주세요", " ".join(exc.messages), 400)
    messages.success(request, "공간과 기록을 삭제했어요.")
    return redirect("home")
