"""Routine editing and record-linking request handlers."""

import uuid
from datetime import date
from urllib.parse import urlencode

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from care import services
from care.forms import RoutineForm
from care.models import Routine, RoutineItem
from care.presentation import forms as ui_forms
from care.presentation.records import record_cards
from care.services.routines import link_candidates, suggested_activity
from care.views.common import add_form_error, error


@require_http_methods(["GET", "POST"])
def routine_edit(request, room_id, routine_id=None):
    room, member = services.get_room(request, room_id)
    services.require_manager(member)
    instance = get_object_or_404(Routine, pk=routine_id, room=room) if routine_id else None
    form = RoutineForm(request.POST or None, room=room, visible_keys=services.visible_modules(member), instance=instance)
    if request.method == "GET" and instance is None and request.GET.get("suggested") == "1":
        choices = dict(form.fields["modules"].choices)
        key = suggested_activity(room, choices)
        if key:
            form.initial.update(name=choices[key], modules=[key])
    if ui_forms.in_dialog(request) and instance is None:
        form.fields["request_token"].required=True
    # Present the actual task first, rather than starting a long form with dates.
    form.order_fields(["name","at","weekdays","modules","preset","start_date","end_date","assignee","note","active","version","module_order","request_token"])
    status = 200
    if request.method == "POST" and form.is_valid():
        try:
            routine=services.save_routine(member, form, routine_id)
            if ui_forms.in_dialog(request):
                return ui_forms.saved(request,"루틴을 저장했어요.",reverse("routines",args=[room.pk]),id=str(routine.pk))
            messages.success(request, "루틴을 저장했어요. 바꾼 내용은 오늘부터 적용돼요.")
            return redirect("routines", room_id=room.pk)
        except ValidationError as exc:
            add_form_error(form, exc)
            status = 409 if isinstance(exc, services.Conflict) else 400
    elif request.method == "POST":
        status = 422
    return ui_forms.render_input(request, "care/components/form.html", {"title": "루틴 수정" if instance else "새 루틴", "intro": "같은 시간에 할 활동을 묶어 주세요. 기록을 남기면 완료로 표시돼요.",
                  "form": form, "submit_label": "루틴 저장", "back_url": reverse("routines", args=[room.pk]), "active_tab": "routines", "routine_form": True}, status=status)


@require_http_methods(["GET", "POST"])
def routine_link(request, room_id, item_id):
    room, member = services.get_room(request, room_id)
    item = get_object_or_404(RoutineItem.objects.select_related("routine"), pk=item_id, routine__room=room)
    services.require_module(member, item.module)
    try:
        day = date.fromisoformat(request.POST.get("date", "") if request.method == "POST" else request.GET.get("date", ""))
        if request.method == "GET":
            services.require_routine_slot(member, item.pk, day, item.module)
    except (ValueError, ValidationError) as exc:
        return error(request, "루틴 날짜를 확인해 주세요", " ".join(exc.messages) if isinstance(exc, ValidationError) else "올바른 날짜를 선택해 주세요.")
    problem = ""
    if request.method == "POST":
        try:
            activity_id = uuid.UUID(request.POST.get("activity", ""))
            services.link_activity(member, item.pk, day, activity_id)
            messages.success(request, "기존 기록을 연결했어요.")
            return redirect(reverse("routines", args=[room.pk]) + "?" + urlencode({"date": day.isoformat()}))
        except (ValueError, ValidationError) as exc:
            problem = " ".join(exc.messages) if isinstance(exc, ValidationError) else "연결할 기록을 선택해 주세요."
    candidates = link_candidates(member, item, day)
    return render(request, "care/routines/routine_link.html", {"title": "기존 기록 연결", "item": item, "day": day, "candidates": record_cards(candidates, member), "problem": problem, "active_tab": "routines"})
