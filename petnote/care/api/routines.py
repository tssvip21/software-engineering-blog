"""JSON commands and read models for scheduled care and automatic records."""
import json
import uuid
from datetime import date

from django import forms
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.urls import path

from care import services
from care.automation_forms import (
    AutomaticBulkCorrectionForm,
    AutomationRuleForm,
    ConfirmAutomaticForm,
)
from care.forms import RoutineForm
from care.models import (
    AutomaticOccurrence,
    AutomaticRecordRule,
    CareCadence,
    Routine,
    RoutineItem,
)
from care.modules import record_summary
from care.services import automation, cadences, completion, record_actions, schedule
from care.services.routines import definitions, link_candidates

from .common import ApiProblem, form_schema, invalid_form, ok, room_endpoint
from .management import persist, posted, saved, token_field
from .record_schema import selectable_form_schema


def calendar_day(raw):
    value = forms.DateField().clean(raw)
    if value in (date.min, date.max):
        raise ValidationError("일정 날짜를 확인해 주세요.")
    return value


def day_of(request, member, *, required=True):
    source = request.api_data if request.method == "POST" else request.GET
    raw = source.get("date")
    if not required and raw is None:
        return services.local_date(member.room)
    if not isinstance(raw, str):
        raise ApiProblem(422, "validation_error", "일정 날짜를 YYYY-MM-DD 형식으로 보내 주세요.")
    return calendar_day(raw)


def routine_view(row):
    obj = row["routine"]
    return {**saved(obj), "name": row["name"], "note": row["note"], "at": obj.at,
            "active": obj.active, "start_date": obj.start_date, "end_date": obj.end_date,
            "assignee_id": obj.assignee_id, "weekdays": obj.weekdays, "editable": row["editable"],
            "items": [{"id": item.pk, "module": item.module, "position": item.position}
                      for item in row["items"]]}


def routine_form(request, member, instance=None):
    data = posted(request, RoutineForm, list_fields=("module_order",))
    if data is not None and isinstance(request.api_data.get("module_order"), list):
        data["module_order"] = json.dumps(request.api_data["module_order"])
    return RoutineForm(data, room=member.room, visible_keys=services.visible_modules(member), instance=instance)


@room_endpoint("GET", "POST")
def routines(request, member, routine_id=None):
    if request.method == "POST":
        services.require_manager(member)
        instance = get_object_or_404(Routine, room=member.room, pk=routine_id) if routine_id else None
        form = routine_form(request, member, instance)
        return persist(request, member, form, "api.routine.save", str(routine_id or "new"),
                       lambda actor: saved(services.save_routine(actor, form, routine_id, _receipt=True)), create=instance is None)
    rows = definitions(member, routine_id=routine_id)
    if routine_id:
        if not rows:
            raise Http404()
        result = {"item": routine_view(rows[0])}
        if member.can_manage:
            result["form"] = form_schema(token_field(routine_form(request, member, rows[0]["routine"])))
        return ok(result)
    return ok({"items": [routine_view(row) for row in rows], "can_manage": member.can_manage})


@room_endpoint("GET")
def routine_new(request, member):
    services.require_manager(member)
    return ok({"form": form_schema(token_field(routine_form(request, member)))})


def schedule_entry(entry):
    row = {key: entry[key] for key in ("key", "item_id", "routine_id", "date", "at", "name", "note", "module",
                                      "active", "done", "automatic", "skipped", "paused", "due", "state")}
    activity = entry["activity"]
    row.update(assignee=entry["assignee_name"], performed_by=entry["performed_by"], performed_at=entry["performed_at"])
    row["activity_id"] = activity.pk if activity else None
    occurrence = getattr(activity, "automatic_occurrence", None) if activity and entry["automatic"] else None
    row["confirm_occurrence_id"] = occurrence.pk if occurrence and entry["can_confirm"] else None
    return row


@room_endpoint("GET")
def schedule_day(request, member):
    day = day_of(request, member, required=False)
    return ok({"date": day, "items": [schedule_entry(entry) for entry in schedule.opportunities(member, day, day, include_links=False)]})


@room_endpoint("GET", "POST")
def complete(request, member, item_id):
    day = day_of(request, member)
    data = posted(request)
    token = forms.UUIDField().clean(data.get("client_key")) if data is not None else (
        forms.UUIDField().clean(request.GET["client_key"]) if "client_key" in request.GET else uuid.uuid4())
    if data is not None:
        replay = completion.replay_if_saved(member, item_id, day, data, token)
        if replay is not None:
            return completion_response(replay)
    item, snap, preset = completion.request_context(member, item_id, day)
    form = completion.completion_form(member, item, snap, preset, day, token, data, catalogue_picker=False)
    if data is None:
        return ok({"module": item.module, "name": completion.safe_title(member, snap), "date": day,
                   "form": selectable_form_schema(member, form)})
    if not form.is_valid():
        return invalid_form(form)
    return completion_response(completion.save_completion(member, item_id, day, form))


def completion_response(result):
    return ok({k: result[k] for k in ("id", "version", "module", "status", "created", "changed", "message", "replayed") if k in result},
              status=201 if result.get("created") else 200)


@room_endpoint("POST")
def skip(request, member, item_id):
    day = day_of(request, member)
    item = get_object_or_404(RoutineItem, routine__room=member.room, pk=item_id)
    result = record_actions.perform(member, {"operation": "routine_skip", "module": item.module,
        "routine_item": str(item_id), "date": day.isoformat(), "token": str(forms.UUIDField().clean(request.api_data.get("request_token"))),
        "fields": {"note": forms.CharField(required=False, max_length=300).clean(request.api_data.get("note"))}})
    return ok({k: result[k] for k in ("id", "version", "module", "changed", "message", "replayed") if k in result})


@room_endpoint("GET", "POST")
def link(request, member, item_id):
    day = day_of(request, member)
    item = get_object_or_404(RoutineItem, routine__room=member.room, pk=item_id)
    services.require_module(member, item.module)
    if request.method == "POST":
        activity_id = forms.UUIDField().clean(request.api_data.get("activity_id"))
        run = services.link_activity(member, item_id, day, activity_id)
        return ok({"item_id": item_id, "date": day, "activity_id": run.activity_id})
    services.require_routine_slot(member, item_id, day, item.module)
    return ok({"items": [{"id": row.pk, "module": row.module, "version": row.version, "occurred_at": row.occurred_at,
                          "summary": record_summary(row.module, row.payload)} for row in link_candidates(member, item, day)]})


def cadence_info(obj):
    return {**saved(obj), "title": obj.title, "module": obj.module, "variant_field": obj.variant_field,
            "variant_value": obj.variant_value, "first_due": obj.first_due, "interval": obj.interval,
            "unit": obj.unit, "active": obj.active}


@room_endpoint("GET", "POST")
def cadence_list(request, member, cadence_id=None):
    if request.method == "POST":
        services.require_manager(member)
        obj = get_object_or_404(CareCadence, pk=cadence_id, room=member.room) if cadence_id else None
        form = cadences.CadenceForm(posted(request, cadences.CadenceForm), member=member, instance=obj)
        return persist(request, member, form, "api.cadence.save", str(cadence_id or "new"),
                       lambda actor: saved(cadences.save(actor, form, cadence_id)), create=obj is None)
    if cadence_id:
        obj = get_object_or_404(CareCadence, room=member.room, pk=cadence_id)
        services.require_module(member, obj.module)
        result = {"item": cadence_info(obj)}
        if member.can_manage:
            result["form"] = form_schema(token_field(cadences.CadenceForm(member=member, instance=obj)))
        return ok(result)
    rows = []
    for row in cadences.schedule(member, include_paused=True):
        item = cadence_info(row["cadence"])
        item.update({k: row[k] for k in ("next_due", "due", "paused", "snoozed", "overdue_days")})
        item["last_record_id"] = row["last"].pk if row["last"] else None
        rows.append(item)
    return ok({"items": rows, "can_manage": member.can_manage})


@room_endpoint("GET")
def cadence_new(request, member):
    services.require_manager(member)
    return ok({"form": form_schema(token_field(cadences.CadenceForm(member=member)))})


class SnoozeForm(forms.Form):
    until = forms.DateField()
    version = forms.IntegerField(min_value=1)


@room_endpoint("POST")
def snooze(request, member, cadence_id):
    services.require_manager(member)
    obj = get_object_or_404(CareCadence, pk=cadence_id, room=member.room)
    services.require_module(member, obj.module)
    form = SnoozeForm(posted(request, SnoozeForm))
    def save(actor):
        return saved(cadences.snooze(actor, cadence_id, form.cleaned_data["version"], form.cleaned_data["until"]))
    return persist(request, member, form, "api.cadence.snooze", str(cadence_id), save)


@room_endpoint("GET")
def automatic_rules(request, member):
    rows = []
    for row in automation.settings_rows(member):
        item, rule = row["item"], row["rule"]
        rows.append({"item_id": item.pk, "routine_id": item.routine_id, "routine_name": item.routine.name,
                     "module": item.module, "module_label": row["module_name"], "summary": row["summary"],
                     "rule_id": rule.pk if rule else None, "version": rule.version if rule else 0,
                     "enabled": bool(rule and rule.enabled), "last_error": rule.last_error if rule else ""})
    return ok({"items": rows})


@room_endpoint("GET", "POST")
def automatic_rule(request, member, item_id):
    services.require_manager(member)
    item = get_object_or_404(RoutineItem.objects.select_related("routine", "preset"), pk=item_id, routine__room=member.room)
    services.require_module(member, item.module)
    if item.module not in automation.AUTOMATIC_FIELDS:
        raise Http404()
    rule = AutomaticRecordRule.objects.filter(room=member.room, item=item).first()
    form = AutomationRuleForm(posted(request, AutomationRuleForm), member=member, item=item, rule=rule)
    def save(actor):
        data = form.cleaned_data
        obj = automation.configure_rule(actor, item_id, enabled=data["enabled"], preset_id=getattr(data.get("preset"), "pk", None),
                                        expected_version=data["version"])
        return {**saved(obj), "enabled": obj.enabled}
    return persist(request, member, form, "api.automation.save", str(item_id), save)


@room_endpoint("GET", "POST")
def bulk_preview(request, member, rule_id):
    services.require_manager(member)
    rule = get_object_or_404(AutomaticRecordRule.objects.select_related("item"), pk=rule_id, room=member.room)
    services.require_module(member, rule.item.module)
    if rule.item.module not in automation.AUTOMATIC_FIELDS:
        raise Http404()
    source = request.api_data if request.method == "POST" else request.GET
    form = AutomaticBulkCorrectionForm(posted(request, AutomaticBulkCorrectionForm), member=member, rule=rule, selected_field=source.get("field"))
    if request.method != "POST":
        return ok({"form": form_schema(form)})
    if not form.is_valid():
        return invalid_form(form)
    data = form.cleaned_data
    value = data["new_value"]
    batch, token = automation.preview_bulk(member, rule_id, start=data["start"], end=data["end"],
        changes={data["field"]: str(value.pk) if hasattr(value, "pk") else services.json_safe(value)},
        include_modified=data["include_modified"], update_future=data["update_future"], reason=data["reason"],
        request_token=data["request_token"])
    details = batch.preview
    return ok({"id": batch.pk, "signed_preview": token, "expires_at": batch.expires_at, "start": details["start"],
               "end": details["end"], "count": details["count"], "excluded": details["excluded"],
               "rows": [{k: row[k] for k in ("id", "occurrence_id", "day", "before_text", "after_text", "modified") if k in row}
                        for row in details["rows"]],
               "future_before": details["future_before"], "future_after": details["future_after"]})


@room_endpoint("POST")
def bulk_apply(request, member):
    token = forms.CharField(max_length=2048).clean(request.api_data.get("signed_preview"))
    return ok(automation.apply_bulk(member, token))


@room_endpoint("GET", "POST")
def confirm(request, member, occurrence_id):
    occurrence = get_object_or_404(AutomaticOccurrence.objects.select_related("activity", "rule__room", "rule_version"),
                                  pk=occurrence_id, rule__room=member.room)
    record = occurrence.activity
    if not record or not services.can_edit_record(member, record) or record.voided:
        raise PermissionDenied()
    form = ConfirmAutomaticForm.for_occurrence(occurrence, posted(request, ConfirmAutomaticForm))
    if request.method != "POST":
        schema = form_schema(form)
        if form.initial_instant:
            next(field for field in schema["fields"] if field["name"] == "actual_at")["initial"] = form.initial_instant.isoformat()
        return ok({"form": schema, "day": occurrence.day, "timezone": str(form.zone),
                   "state": occurrence.state, "activity_id": record.pk})
    if not form.is_valid():
        return invalid_form(form)
    record = automation.confirm_occurrence(member, occurrence_id, expected_version=form.cleaned_data["version"],
                                            actual_at=form.cleaned_data["actual_at"])
    return ok({"activity_id": record.pk, "version": record.version, "state": "confirmed"})


base = "rooms/<uuid:room_id>/"
urlpatterns = [
    path(base+"routines/", routines, name="routines"),
    path(base+"routines/form/", routine_new, name="routine-form"),
    path(base+"routines/schedule/", schedule_day, name="routine-schedule"),
    path(base+"routines/<uuid:routine_id>/", routines, name="routine-detail"),
    path(base+"routines/items/<uuid:item_id>/complete/", complete, name="routine-complete"),
    path(base+"routines/items/<uuid:item_id>/skip/", skip, name="routine-skip"),
    path(base+"routines/items/<uuid:item_id>/link/", link, name="routine-link"),
    path(base+"cadences/", cadence_list, name="cadences"),
    path(base+"cadences/form/", cadence_new, name="cadence-form"),
    path(base+"cadences/<uuid:cadence_id>/", cadence_list, name="cadence-detail"),
    path(base+"cadences/<uuid:cadence_id>/snooze/", snooze, name="cadence-snooze"),
    path(base+"automatic-records/", automatic_rules, name="automatic-rules"),
    path(base+"automatic-records/items/<uuid:item_id>/", automatic_rule, name="automatic-rule"),
    path(base+"automatic-records/<uuid:rule_id>/preview/", bulk_preview, name="automatic-preview"),
    path(base+"automatic-records/apply/", bulk_apply, name="automatic-apply"),
    path(base+"automatic-records/confirm/<uuid:occurrence_id>/", confirm, name="automatic-confirm"),
]
