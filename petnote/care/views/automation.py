"""Room-scoped automation settings, correction preview and explicit confirmation."""
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db.models import OuterRef, Subquery
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from care import services
from care.automation_forms import AutomationRuleForm, AutomaticBulkCorrectionForm, ConfirmAutomaticForm
from care.models import AutomaticOccurrence, AutomaticRecordRule, AutomaticRuleVersion, RoutineItem
from care.modules import MODULES, record_summary
from care.services import automation
from care.views.common import add_form_error, error


@require_http_methods(["GET", "POST"])
def automation_settings(request, room_id, item_id=None):
    room, member = services.get_room(request, room_id)
    services.require_manager(member)
    if item_id is None:
        items = RoutineItem.objects.filter(routine__room=room, active=True,
            module__in=automation.AUTOMATIC_FIELDS).select_related("routine", "preset", "automatic_rule").annotate(
                automatic_snapshot=Subquery(AutomaticRuleVersion.objects.filter(rule_id=OuterRef("automatic_rule__pk"))
                    .order_by("-effective_at", "-number").values("snapshot")[:1]))
        rows = []
        for item in items:
            rule = getattr(item, "automatic_rule", None)
            snapshot = item.automatic_snapshot
            rows.append({"item": item, "module_name": MODULES[item.module].name, "rule": rule,
                         "summary": record_summary(item.module, snapshot.get("payload", {})) if snapshot else "저장 설정을 선택해 주세요."})
        return render(request, "care/automation/index.html", {"rows": rows, "active_tab": "routines", "title": "반복 자동 기록"})
    item = get_object_or_404(RoutineItem.objects.select_related("routine", "preset"), pk=item_id, routine__room=room)
    if item.module not in automation.AUTOMATIC_FIELDS:
        return error(request, "자동 기록할 수 없는 기능", "이 기능은 직접 측정하거나 수행한 뒤 기록해 주세요.")
    services.require_module(member, item.module)
    rule = AutomaticRecordRule.objects.filter(item=item).first()
    form = AutomationRuleForm(request.POST if request.method == "POST" else None, member=member, item=item, rule=rule)
    status = 200
    if request.method == "POST" and form.is_valid():
        try:
            automation.configure_rule(member, item.pk, enabled=form.cleaned_data["enabled"],
                preset_id=getattr(form.cleaned_data.get("preset"), "pk", None), expected_version=form.cleaned_data.get("version"))
            messages.success(request, "자동 기록 설정을 저장했어요. 설정한 이후의 회차부터 적용돼요.")
            return redirect("automation_settings", room_id=room.pk)
        except ValidationError as exc:
            add_form_error(form, exc)
            status = 409 if isinstance(exc, services.Conflict) else 400
    elif request.method == "POST":
        status = 422
    return render(request, "care/form.html", {"title": item.routine.name + " · " + MODULES[item.module].name,
        "intro": "자동 기록은 설정값으로 표시돼요. 실제 수행 여부는 나중에 따로 확인할 수 있어요.",
        "form": form, "submit_label": "자동 기록 설정 저장", "back_url": reverse("automation_settings", args=[room.pk]), "active_tab": "routines"}, status=status)


@require_http_methods(["GET", "POST"])
def automation_bulk(request, room_id, rule_id):
    room, member = services.get_room(request, room_id)
    services.require_manager(member)
    rule = get_object_or_404(AutomaticRecordRule.objects.select_related("item__routine"), pk=rule_id, room=room)
    services.require_module(member, rule.item.module)
    selected = request.POST.get("field") if request.method == "POST" else request.GET.get("field")
    form = AutomaticBulkCorrectionForm(request.POST if request.method == "POST" else None, member=member, rule=rule, selected_field=selected)
    status = 200
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        value = data["new_value"]
        value = str(value.pk) if hasattr(value, "pk") else services.json_safe(value)
        try:
            batch, token = automation.preview_bulk(member, rule.pk, start=data["start"], end=data["end"],
                changes={data["field"]: value}, include_modified=data["include_modified"],
                update_future=data["update_future"], request_token=data["request_token"], reason=data["reason"])
            return render(request, "care/automation/preview.html", {"rule": rule, "batch": batch,
                "preview": batch.preview, "signed_preview": token, "active_tab": "routines", "title": "변경 내용 확인"})
        except ValidationError as exc:
            add_form_error(form, exc)
            status = 409 if isinstance(exc, services.Conflict) else 400
    elif request.method == "POST":
        status = 422
    return render(request, "care/automation/bulk.html", {"rule": rule, "form": form, "active_tab": "routines", "title": "기간 일괄 수정"}, status=status)


@require_POST
def automation_apply(request, room_id):
    room, member = services.get_room(request, room_id)
    try:
        result = automation.apply_bulk(member, request.POST.get("signed_preview", ""))
    except ValidationError as exc:
        return error(request, "변경 내용을 다시 확인해 주세요", " ".join(exc.messages), status=409)
    messages.success(request, f"자동 기록 {result['count']}건을 수정했어요. 해당 기간과 비교 기간의 통계도 새 기록으로 계산돼요.")
    return redirect("automation_settings", room_id=room.pk)


@require_http_methods(["GET", "POST"])
def automation_confirm(request, room_id, occurrence_id):
    room, member = services.get_room(request, room_id)
    occurrence = get_object_or_404(AutomaticOccurrence.objects.select_related("activity", "rule__item__routine"),
                                  pk=occurrence_id, rule__room=room)
    activity = occurrence.activity
    if not activity or not services.can_edit_record(member, activity):
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied("이 기록을 확인할 권한이 없어요.")
    initial = {"version": activity.version}
    if occurrence.day == timezone.localdate():
        initial["actual_at"] = timezone.localtime().strftime("%Y-%m-%dT%H:%M")
    form = ConfirmAutomaticForm(request.POST if request.method == "POST" else None, initial=initial)
    status = 200
    if request.method == "POST" and form.is_valid():
        try:
            automation.confirm_occurrence(member, occurrence.pk, expected_version=form.cleaned_data["version"], actual_at=form.cleaned_data["actual_at"])
            messages.success(request, "실제 수행한 기록으로 확인했어요. 실제 먹은 양은 별도로 기록해 주세요.")
            return redirect("record_detail", room_id=room.pk, activity_id=activity.pk)
        except ValidationError as exc:
            add_form_error(form, exc)
            status = 409 if isinstance(exc, services.Conflict) else 400
    elif request.method == "POST":
        status = 422
    return render(request, "care/form.html", {"title": "실제 수행 확인", "intro": "자동으로 남긴 내용과 실제 수행한 시각을 확인해 주세요.",
        "form": form, "submit_label": "실제 수행으로 확인", "back_url": reverse("records", args=[room.pk]), "active_tab": "records"}, status=status)
