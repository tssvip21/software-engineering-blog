"""Record form, detail and cancellation request handlers."""

import uuid
from datetime import date

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import OperationalError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from care import services
from care.forms import CancelForm, RecordForm
from care.models import Activity
from care.modules import MODULES, payload_display
from care.presentation import forms as ui_forms
from care.presentation.records import record_card, routine_reference
from care.services.common import datetime_for_day
from care.services.records import replay_change_notice
from care.presentation.records import record_return, with_return
from care.views.common import add_form_error, error


@require_http_methods(["GET", "POST"])
def record_new(request, room_id, module):
    room, member = services.get_room(request, room_id)
    return record_form_view(request, room, member, module)


@require_http_methods(["GET", "POST"])
def record_edit(request, room_id, activity_id):
    room, member = services.get_room(request, room_id)
    activity = get_object_or_404(Activity, pk=activity_id, room=room)
    return record_form_view(request, room, member, activity.module, activity)


def record_form_view(request, room, member, module, activity=None):
    disabled = None
    try:
        services.require_module(member, module, adding=activity is None)
    except ValidationError as exc:
        if request.method != "POST" or not request.POST:
            return error(request, "사용하지 않는 기능이에요", " ".join(exc.messages), 409)
        disabled = " ".join(exc.messages)
    if activity and not services.can_edit_record(member, activity):
        raise PermissionDenied("내가 남긴 기록만 고칠 수 있어요.")
    if activity and activity.voided and request.method == "GET":
        return error(request, "취소한 기록이에요", "필요하면 새로 기록해 주세요.", 409)
    initial = {}
    if request.method == "GET":
        if request.GET.get("routine_item"):
            try:
                item_id = uuid.UUID(request.GET["routine_item"])
                day = date.fromisoformat(request.GET.get("date", ""))
                item = services.require_routine_slot(member, item_id, day, module)
                initial.update({"routine_item": item.pk, "routine_date": day})
                if day != services.local_date(room):
                    initial["occurred_at"] = datetime_for_day(room, day, item.routine.at)
            except (ValueError, ValidationError) as exc:
                return error(request, "루틴 정보를 확인해 주세요", " ".join(exc.messages) if isinstance(exc, ValidationError) else "올바른 날짜를 선택해 주세요.")
        if request.GET.get("start") == "1" and module in ("walk", "shedding"):
            initial["status"] = "active"
    form = RecordForm(request.POST or None, room=room, module=module, member=member, instance=activity, initial=initial)
    if request.method == "GET" and activity and request.GET.get("finish") == "1" and activity.status == "active":
        form.initial.update({"status": "done", "ended_at": timezone.localtime()})
    status = 200
    if disabled:
        form.add_error(None, disabled + " 다시 켠 후에 이 입력창에서 저장해 주세요.")
        status = 409
    elif activity and activity.voided:
        # Keep the submitted draft visible. A conflict is not an uncertain save.
        form.add_error(None, "이미 취소된 기록이라 저장하지 않았어요. 필요한 내용은 새 기록으로 남겨 주세요.")
        status = 409
    elif request.method == "POST" and form.is_valid():
        try:
            record, changed = services.save_activity(member, module, form, activity.pk if activity else None)
            notice = None if changed else replay_change_notice(record)
            message = notice or ("기록을 저장했어요." if changed else "이미 저장한 기록이에요.")
            if ui_forms.in_dialog(request):
                return ui_forms.saved(request,message,reverse("record_detail",args=[room.pk,record.pk]),id=str(record.pk),changed=changed)
            messages.add_message(request, messages.INFO if notice else messages.SUCCESS, message)
            return redirect(with_return(reverse("record_detail", args=[room.pk, record.pk]), record_return(request, room)))
        except ValidationError as exc:
            add_form_error(form, exc)
            status = 409 if isinstance(exc, services.Conflict) else 400
        except OperationalError:
            form.add_error(None, "지금은 기록을 저장할 수 없어요. 잠시 후 다시 저장해 주세요.")
            status = 503
    return ui_forms.render_input(request, "care/records/record_form.html", {"title": MODULES[module].name + (" 기록 수정" if activity else " 기록"), "form": form,
                  "spec": MODULES[module], "activity": activity, "active_tab": "modules", "return_to": record_return(request, room), "back_url": with_return(reverse("record_detail", args=[room.pk, activity.pk]), record_return(request, room)) if activity else reverse("module", args=[room.pk, module])}, status=status)


@require_GET
def record_detail(request, room_id, activity_id):
    room, member = services.get_room(request, room_id)
    activity = get_object_or_404(Activity.objects.select_related("author", "performer", "routine_run__item__routine"), pk=activity_id, room=room)
    services.require_module(member, activity.module)
    record_card(activity, member)
    activity.can_recover = activity.voided and services.can_edit_record(member, activity)
    from care.reporting.display_values import rounded_originals
    activity.exact_numeric_values = rounded_originals(activity.module,activity.shared_payload)
    from care.inventory.supplies import hidden_stock_names, revision_visible
    hidden = hidden_stock_names(member) if activity.module == 'inventory' else set()
    revisions = [row for row in activity.revisions.select_related("actor")
                 if revision_visible(member, activity, row, hidden_names=hidden)]
    from care.services.record_visibility import shared_record_text
    for revision in revisions:
        revision.after_values = payload_display(activity.module, shared_record_text(member, activity.module, revision.after.get("payload", {}), revision.after.get("note"), recorded_at=activity.created_at)[0])
        revision.before_values = payload_display(activity.module, shared_record_text(member, activity.module, revision.before.get("payload", {}), revision.before.get("note"), recorded_at=activity.created_at)[0]) if revision.before else []
    run = routine_reference(activity, member)
    automatic = getattr(activity, 'automatic_occurrence', None) if activity.origin_label else None
    return render(request, "care/records/record_detail.html", {"title": activity.spec.name + " 기록", "activity": activity, "details": payload_display(activity.module, activity.shared_payload, status=activity.status),
                  "automatic": automatic, "revisions": revisions, "run": run, "return_to": record_return(request, room), "edit_url": with_return(reverse("record_edit", args=[room.pk, activity.pk]) + ("?finish=1" if activity.status == "active" else ""), record_return(request, room)), "cancel_form": CancelForm(initial={"version": activity.version}), "active_tab": "records"})


@require_POST
def record_cancel(request, room_id, activity_id):
    room, member = services.get_room(request, room_id)
    activity = get_object_or_404(Activity, pk=activity_id, room=room)
    services.require_module(member, activity.module)
    form = CancelForm(request.POST)
    status = 400
    if form.is_valid():
        try:
            services.cancel_activity(member, activity.pk, form.cleaned_data["version"], form.cleaned_data["reason"])
            messages.success(request, "기록을 취소했어요. 통계에서 빠져요.")
            return redirect(with_return(reverse("record_detail", args=[room.pk, activity.pk]), record_return(request, room)))
        except ValidationError as exc:
            add_form_error(form, exc)
            status = 409 if isinstance(exc, services.Conflict) else 400
    return render(request, "care/components/form.html", {"title": "기록 취소", "intro": "입력값을 확인한 뒤 다시 시도해 주세요.", "form": form,
                  "submit_label": "기록 취소", "danger": True, "back_url": reverse("record_detail", args=[room.pk, activity.pk]), "active_tab": "records"}, status=status)
