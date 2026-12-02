"""Shared home dashboard, notices and direct record commands."""
from datetime import date, timedelta
from uuid import UUID

from django.shortcuts import get_object_or_404
from django.urls import path, reverse

from care import services
from care.modules import SELECTABLE_MODULES
from care.presentation.dashboard import board_data, today_context
from care.presentation.records import record_cards
from care.presentation.timeline import day_entries
from care.reporting.statistics_data import numeric
from care.services import record_actions, schedule
from care.services.completion import NeedsInput
from .common import ApiProblem, ok, room_endpoint
from .routines import schedule_entry


def _measurement(tile):
    display = tile["display"]
    raw = tile.get("_raw_value", tile.get("value"))
    ratio = tile.get("ratio")
    return {"value": raw, "numeric_value": numeric(raw), "ratio": {k: numeric(v) for k, v in ratio.items()} if ratio else None,
            "unit": tile.get("unit", ""),
            "display_value": display.value, "display_unit": display.unit,
            "exact": display.exact, "rounded": display.rounded}


def _tile(card):
    tile = card["tile"]
    default = card["default_preset"]
    return {"module": card["spec"].key, "name": card["spec"].name, "category": card["category"],
            "enabled": card["enabled"], "pinned": card["pinned"],
            "value": None if tile["empty"] else _measurement(tile),
            "caption": tile["caption"], "latest": card["latest"],
            "secondary": [{**_measurement(row), "label": row["label"], "note": row.get("note", "")}
                          for row in tile["secondary"]],
            "quick_action": {"label": card["action_label"], "instant": card["instant"], "timer": card["is_timer"],
                             "default_preset_id": default.pk if default else None,
                             "presets": [{"id": p.pk, "name": p.title, "version": p.version} for p in card["presets"]]}}


def _record(row):
    if row is None:
        return None
    return {"id": row.pk, "module": row.module, "version": row.version, "occurred_at": row.occurred_at,
            "ended_at": row.ended_at, "status": row.status, "status_label": row.display_status, "summary": row.brief,
            "can_edit": row.can_edit, "time_is_scheduled": row.scheduled_time}


def _notice(row):
    return {k: row[k] for k in ("key", "stage", "title", "due", "timing", "module", "kind", "resource_id", "resource_type")}


@room_endpoint("GET")
def today(request, member):
    data = today_context(member)
    return ok({"date": data["day"], "timezone": member.room.timezone, "revision": member.room.revision,
               "completed_records": data["today_count"], "latest_record": _record(data["latest_record"]),
               "recent": [_record(row) for row in data["recent"]], "ongoing": [_record(row) for row in data["ongoing"]],
               "modules": [_tile(card) for card in data["cards"]],
               "schedule": {"total": data["routine_total"], "done": data["routine_done"],
                            "remaining": data["open_routines"], "percent": data["routine_progress"],
                            "items": [schedule_entry(row) for row in data["schedule_entries"]]},
               "notices": [_notice(row) for row in data["notices"]]})


@room_endpoint("GET")
def timeline(request, member):
    current = services.local_date(member.room)
    try:
        raw = request.GET.get("date", current.isoformat())
        day = date.fromisoformat(raw)
        if day.isoformat() != raw or not current - timedelta(days=366) <= day <= current + timedelta(days=31):
            raise ValueError()
        person_id = UUID(request.GET["member"]) if "member" in request.GET else None
    except ValueError:
        raise ApiProblem(422, "validation_error", "날짜와 구성원을 확인해 주세요.") from None
    person = get_object_or_404(member.room.members, pk=person_id, active=True) if person_id else None
    entries = day_entries(member, day, person)
    for group in entries["groups"]:
        for item in group["items"]:
            if item["kind"] == "todo":
                item["routine"] = schedule_entry(item.pop("row"))
    return ok({"date": day, "timezone": member.room.timezone, "member_id": person_id, **entries})


@room_endpoint("GET")
def board(request, member, module=None):
    if module:
        services.require_module(member, module)
    cards, records = board_data(member, module=module, enabled_only=module is None)
    ongoing = record_cards((r for r in records if r.status == "active"), member)
    return ok({"date": services.local_date(member.room), "modules": [_tile(card) for card in cards],
               "requested_module": module, "canonical_module": schedule.logical_module(module) if module else None,
               "ongoing": [_record(r) for r in ongoing],
               "can_add": bool(module and module in SELECTABLE_MODULES and any(c["enabled"] for c in cards))})


@room_endpoint("GET")
def notices(request, member):
    return ok({"enabled": member.notices_enabled, "notices": [_notice(row) for row in schedule.notices(member)]})


@room_endpoint("POST")
def dismiss(request, member):
    key, stage = request.api_data.get("key"), request.api_data.get("stage")
    if not isinstance(key, str) or not isinstance(stage, str):
        raise ApiProblem(422, "validation_error", "닫을 안내와 시점을 확인해 주세요.")
    return ok({"changed": schedule.dismiss(member, key, stage)})


@room_endpoint("POST")
def action(request, member):
    try:
        result = record_actions.perform(member, request.api_data)
    except NeedsInput as exc:
        raise ApiProblem(422, "input_required", " ".join(exc.messages), {
            row["name"]: [{"message": text, "code": "invalid"} for text in row["messages"]]
            for row in exc.fields}) from None
    fields = ("id", "version", "module", "created", "changed", "status", "message", "requires_confirmation",
              "undo_allowed", "started_at", "routine_key", "routine_title")
    data = {k: result[k] for k in fields if k in result}
    data["replayed"] = bool(result.get("replayed"))
    if result.get("id"):
        record_args = [member.room_id, result["id"]]
        data["record_url"] = reverse("api_v1:record", args=record_args)
        if result.get("undo_allowed"):
            data["cancel_url"] = reverse("api_v1:record-cancel", args=record_args)
    return ok(data, status=201 if result.get("created") and not data["replayed"] else 200)


prefix = "rooms/<uuid:room_id>/"
urlpatterns = [
    path(prefix + "timeline/", timeline, name="timeline"),
    path(prefix + "modules/board/", board, name="module-board"),
    path(prefix + "modules/<slug:module>/board/", board, name="module-board-detail"),
    path(prefix + "today/", today, name="today"), path(prefix + "notices/", notices, name="notices"),
    path(prefix + "notices/dismiss/", dismiss, name="dismiss-notice"), path(prefix + "actions/", action, name="action"),
]
