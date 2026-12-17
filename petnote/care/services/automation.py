"""Opt-in scheduled records and reviewable, atomic corrections of their occurrences."""
import hashlib
import json
import time as clock
import uuid
from copy import deepcopy
from datetime import time, timedelta
from zoneinfo import ZoneInfo

from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.db.models import F, OuterRef, Subquery
from django.utils import timezone

from care import services
from care.forms import RecordForm
from care.inventory.ledger import food_effect, product_binding
from care.models import (
    Activity,
    ActivityRevision,
    AutomaticBulkEdit,
    AutomaticOccurrence,
    AutomaticRecordRule,
    AutomaticRuleVersion,
    RecordPreset,
    Room,
    RoutineItem,
    RoutineRun,
)
from care.modules import MODULES, record_summary
from care.services.automatic_worker import RECHECK_INTERVAL
from care.services.common import scheduled_instant
from care.services.presets import input_for
from care.services.presets import snapshot as preset_snapshot
from care.services.products import (
    nutrition_values,
    product_snapshot,
    validate_inventory,
)
from care.services.records import activity_snapshot, check_daily_limit

AUTOMATIC_FIELDS = {
    "meal": ("product", "food_name", "quantity", "unit"),
    "treat": ("product", "food_name", "quantity", "unit", "reason"),
    "water": ("kind", "container", "amount", "unit"),
    "hygiene": ("product", "task", "used_quantity", "used_unit"),
    "cleaning": ("product", "target", "task", "used_quantity", "used_unit"),
}
PREVIEW_SALT = "petnote.automatic-record-correction.v1"


def settings_rows(member):
    services.require_manager(member)
    latest = AutomaticRuleVersion.objects.filter(rule_id=OuterRef("automatic_rule__pk")).order_by("-effective_at", "-number")
    items = RoutineItem.objects.filter(routine__room=member.room, active=True, module__in=AUTOMATIC_FIELDS).select_related(
        "routine", "preset", "automatic_rule").annotate(automatic_snapshot=Subquery(latest.values("snapshot")[:1]))
    rows = []
    for item in items:
        snapshot = item.automatic_snapshot
        rows.append({"item": item, "module_name": MODULES[item.module].name, "rule": getattr(item, "automatic_rule", None),
                     "summary": record_summary(item.module, snapshot.get("payload", {})) if snapshot else "프리셋을 선택해 주세요."})
    return rows


def _digest(value):
    return hashlib.sha256(json.dumps(services.json_safe(value), sort_keys=True,
                                    ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _schedule(item):
    r = item.routine
    return {"name": r.name, "at": r.at.isoformat(), "weekdays": list(r.weekdays),
            "start_date": r.start_date.isoformat(),
            "end_date": r.end_date.isoformat() if r.end_date else None,
            "active": bool(r.active and item.active), "timezone": r.room.timezone,
            "item_id": str(item.pk), "routine_version": r.version}


def _errors(form):
    return " ".join(str(message) for errors in form.errors.values() for message in errors)


def _fixed_snapshot(member, item, preset, *, at):
    if item.module not in AUTOMATIC_FIELDS:
        raise ValidationError("직접 재거나 확인해야 하는 기능은 자동 기록할 수 없어요.")
    if (not preset or preset.room_id != member.room_id or preset.module != item.module
            or not preset.active):
        raise ValidationError("이 루틴에 쓸 프리셋을 골라 주세요.")
    data = input_for(member, item.module, preset, at=at)
    data["performer"] = ""
    form = RecordForm(data, room=member.room, module=item.module, member=member, simple=True, catalogue_picker=False)
    if not form.is_valid():
        raise ValidationError(_errors(form))
    payload = form.cleaned_payload()
    if item.module in ("meal", "treat") and form.cleaned_data.get("quantity") is None:
        raise ValidationError("프리셋에 자동 기록할 양을 입력해 주세요.")
    if item.module == "water" and payload.get("kind") not in ("replace", "refill"):
        raise ValidationError("마신 물의 양은 자동 기록할 수 없어요.")
    product = form.cleaned_data.get("product")
    nutrition = {}
    if item.module in ("meal", "treat"):
        payload["consumed"] = None
        source = product_snapshot(product) if product else None
        if source:
            payload["food_name"] = source["name"]
        nutrition = nutrition_values(payload, source)
        stock = food_effect(payload, product_binding(product))
        if stock:
            payload["_stock"] = stock
    else:
        from care.inventory.supplies import apply_usage
        payload = apply_usage(member, item.module, form.cleaned_data, payload, None)
    payload["_preset"] = preset_snapshot(preset)
    return services.json_safe({"enabled": True, "module": item.module, "payload": payload,
                               "nutrition": nutrition, "note": form.cleaned_data.get("note", ""),
                               "preset": preset_snapshot(preset), "schedule": _schedule(item)})


@transaction.atomic
def configure_rule(member, item_id, *, enabled, preset_id=None, expected_version=None, now=None):
    member = services.fresh_member(member)
    services.require_manager(member)
    now = now or timezone.now()
    item = RoutineItem.objects.select_related("routine__room", "preset").get(
        pk=item_id, routine__room=member.room)
    services.require_module(member, item.module, adding=enabled)
    if item.module not in AUTOMATIC_FIELDS:
        raise ValidationError("이 기능은 자동 기록 대상이 아니에요.")
    rule = AutomaticRecordRule.objects.select_for_update().filter(item=item).first()
    if rule and rule.version != expected_version:
        raise services.Conflict("자동 기록 설정이 바뀌었어요. 새로 확인해 주세요.")
    if not rule and expected_version not in (None, 0):
        raise services.Conflict("자동 기록 설정을 다시 확인해 주세요.")
    preset = RecordPreset.objects.filter(pk=preset_id, room=member.room).first() if preset_id else item.preset
    if enabled:
        if not item.active or not item.routine.active:
            raise ValidationError("사용 중인 루틴에서 자동 기록을 켜 주세요.")
        snap = _fixed_snapshot(member, item, preset, at=now)
    else:
        latest = rule.versions.last() if rule else None
        snap = deepcopy(latest.snapshot) if latest else {"module": item.module, "schedule": _schedule(item)}
        snap["enabled"] = False
    if rule:
        rule.version += 1
        rule.configured_by = member
    else:
        rule = AutomaticRecordRule(room=member.room, item=item, configured_by=member)
    rule.enabled, rule.last_error = bool(enabled), ""
    rule.last_checked_at = None
    rule.save()
    AutomaticRuleVersion.objects.create(rule=rule, number=rule.version, effective_at=now, snapshot=snap)
    services.bump(member.room, member, "automatic.configured", {"rule_id": str(rule.pk), "enabled": enabled})
    return rule


def _pause_after_role_change(rule, now):
    latest = rule.versions.last()
    rule.enabled, rule.last_error = False, "설정한 구성원의 권한이 바뀌어 자동 기록을 멈췄어요. 관리자가 다시 켜 주세요."
    rule.version += 1
    rule.save(update_fields=["enabled", "last_error", "version", "updated_at"])
    if latest:
        snap = deepcopy(latest.snapshot)
        snap["enabled"] = False
        AutomaticRuleVersion.objects.create(rule=rule, number=rule.version, effective_at=now, snapshot=snap)
    services.bump(rule.room, None, "automatic.paused", {"rule_id": str(rule.pk)})


def pause_member_rules(member):
    """Called with the room locked, before another manager can reassign the role."""
    now = timezone.now()
    rules = AutomaticRecordRule.objects.select_for_update(of=("self",)).filter(
        room_id=member.room_id, configured_by=member, enabled=True).select_related("room")
    for rule in rules:
        _pause_after_role_change(rule, now)


def _candidate(versions, day, now):
    candidates = []
    for index, version in enumerate(versions):
        snap = version.snapshot
        schedule = snap.get("schedule", {})
        if snap.get("restored_history") or not snap.get("enabled") or not schedule.get("active"):
            continue
        if day.isoformat() < schedule["start_date"] or (schedule.get("end_date") and day.isoformat() > schedule["end_date"]):
            continue
        if day.weekday() not in schedule["weekdays"]:
            continue
        zone = ZoneInfo(schedule["timezone"])
        due = scheduled_instant(day, time.fromisoformat(schedule["at"]), zone)
        if due is None:
            continue
        end = versions[index + 1].effective_at if index + 1 < len(versions) else None
        if due < version.effective_at or (end and due >= end) or due > now:
            continue
        candidates.append((due, version))
    return min(candidates, key=lambda value: value[0]) if candidates else None


def _generate(rule, member, day, due, version, now):
    occurrence = AutomaticOccurrence.objects.select_for_update().filter(rule=rule, day=day).first()
    if occurrence and occurrence.state != "failed":
        if occurrence.activity_id and occurrence.activity.voided:
            occurrence.state = "suppressed"
            occurrence.save(update_fields=["state", "updated_at"])
        return False
    slot, _ = RoutineRun.objects.select_for_update().get_or_create(item=rule.item, date=day)
    if not occurrence:
        occurrence = AutomaticOccurrence(rule=rule, day=day, due_at=due, rule_version=version)
    if not services.module_enabled_on(member.room, rule.item.module, day):
        occurrence.state = "suppressed"
        occurrence.error = "그날은 꺼 둔 기능이에요."
        occurrence.save()
        return False
    if slot.skipped_at or slot.activity_id:
        occurrence.state = "suppressed" if slot.skipped_at or (slot.activity and slot.activity.voided) else "manual"
        occurrence.error = ""
        occurrence.save()
        return False
    snap = version.snapshot
    payload = deepcopy(snap["payload"])
    payload["_provenance"] = {"source": "automatic", "time_basis": "scheduled",
                              "rule_id": str(rule.pk), "rule_version_id": str(version.pk),
                              "occurrence_id": str(occurrence.pk), "scheduled_at": due.isoformat(),
                              "generated_at": now.isoformat()}
    payload["_schedule"] = {"routine_item": str(rule.item_id), "date": day.isoformat(), "scheduled_at": due.isoformat()}
    if snap["module"] in ("meal", "treat"):
        payload["consumed"] = None
    check_daily_limit(member.room, snap["module"], due)
    activity = Activity.objects.create(
        room=member.room, module=snap["module"], author=member, performer=None,
        occurred_at=due, status="done", payload=payload, nutrition=deepcopy(snap.get("nutrition", {})),
        note=snap.get("note", ""), client_key=uuid.uuid5(rule.pk, day.isoformat()),
        fingerprint=_digest({"rule": str(rule.pk), "day": day, "snapshot": snap}))
    if payload.get("_stock"):
        validate_inventory(member.room)
    slot.activity = activity
    slot.save(update_fields=["activity"])
    occurrence.activity, occurrence.state, occurrence.error = activity, "generated", ""
    occurrence.generated_activity_version = activity.version
    occurrence.save()
    ActivityRevision.objects.create(activity=activity, actor=member, before={}, after=activity_snapshot(activity), reason="루틴 설정에 따른 자동 기록")
    services.bump(member.room, member, "automatic.generated", {"activity_id": str(activity.pk), "rule_id": str(rule.pk)})
    return True


def catch_up_rule(rule_id, *, now=None, max_days=366, force=False, deadline=None, skip_locked=False):
    now = now or timezone.now()
    reference = AutomaticRecordRule.objects.filter(pk=rule_id).values("room_id", "enabled", "last_checked_at").first()
    if (not reference or not reference["enabled"] or
            (not force and reference["last_checked_at"] and now-reference["last_checked_at"] < RECHECK_INTERVAL)):
        return {"created": 0, "errors": 0}
    # Leave the no-work path outside atomic(): SQLite uses BEGIN IMMEDIATE, so
    # entering that transaction would lock writers even without SELECT FOR UPDATE.
    return _catch_up_rule(rule_id, reference["room_id"], now=now,
                          max_days=max(1, min(int(max_days), 3660)), force=force, deadline=deadline,
                          skip_locked=skip_locked)


@transaction.atomic
def _catch_up_rule(rule_id, room_id, *, now, max_days, force, deadline, skip_locked):
    # Automatic callers can revisit a busy room next cycle. They must not spend
    # the whole scheduling budget waiting while unrelated rooms remain due.
    rooms = Room.objects.select_for_update(
        skip_locked=skip_locked and connection.features.has_select_for_update_skip_locked,
    )
    if not rooms.filter(pk=room_id, archived_at__isnull=True).exists():
        return {"created": 0, "errors": 0}
    reference = AutomaticRecordRule.objects.select_related("configured_by__room", "item").filter(pk=rule_id).first()
    if (not reference or not reference.enabled or
            (not force and reference.last_checked_at and now-reference.last_checked_at < RECHECK_INTERVAL)):
        return {"created": 0, "errors": 0}
    try:
        member = services.fresh_member(reference.configured_by)
        services.require_manager(member)
        services.require_module(member, reference.item.module, adding=True)
    except PermissionDenied:
        # A removed manager's authority must not silently revive on a later login.
        rule = AutomaticRecordRule.objects.select_for_update().get(pk=rule_id)
        _pause_after_role_change(rule, now)
        return {"created": 0, "errors": 1}
    except ValidationError:
        AutomaticRecordRule.objects.filter(pk=rule_id).update(
            last_checked_at=now, last_error="권한과 기능 사용 설정을 확인해 주세요.")
        return {"created": 0, "errors": 1}
    rule = AutomaticRecordRule.objects.select_for_update(of=("self",)).select_related("item__routine").get(pk=rule_id)
    if not rule.enabled or (not force and rule.last_checked_at and now - rule.last_checked_at < RECHECK_INTERVAL):
        return {"created": 0, "errors": 0}
    versions = list(rule.versions.all())
    if not versions:
        return {"created": 0, "errors": 0}
    today = now.astimezone(ZoneInfo(member.room.timezone)).date()
    zones = [ZoneInfo(v.snapshot.get("schedule", {}).get("timezone") or member.room.timezone) for v in versions]
    first = rule.cursor_on or versions[0].effective_at.astimezone(zones[0]).date()
    # A timezone change can move the calendar boundary in either direction. Old
    # due dates keep their original zone, while the current local day stays open.
    horizon = max([today, *(now.astimezone(zone).date() for zone in zones)])
    last = min(horizon, first + timedelta(days=max_days - 1))
    days = set(first + timedelta(days=i) for i in range(max(0, (last-first).days+1)))
    # A westward move may put an already due slot on tomorrow's date in the old
    # zone. Give it the single-day budget if today needs no new entry. Keep the
    # cursor on today so the new local schedule is still checked next time.
    if max_days == 1 and first == today < horizon:
        prior_zone_day = today + timedelta(days=1)
        if _candidate(versions, prior_zone_day, now):
            recorded = set(rule.occurrences.filter(day__in=(today, prior_zone_day)).values_list("day", flat=True))
            if prior_zone_day not in recorded and (today in recorded or not _candidate(versions, today, now)):
                days = {prior_zone_day}
    days.update(rule.occurrences.filter(state="failed", day__lte=horizon).values_list("day", flat=True)[:max_days])
    created, errors, last_error, inspected = 0, 0, "", None
    for day in sorted(days):
        if deadline is not None and clock.monotonic() >= deadline:
            break
        if first <= day <= last:
            inspected = day
        candidate = _candidate(versions, day, now)
        if not candidate:
            continue
        due, version = candidate
        try:
            with transaction.atomic():
                created += int(_generate(rule, member, day, due, version, now))
        except ValidationError as exc:
            errors += 1
            last_error = " ".join(exc.messages)[:500]
            AutomaticOccurrence.objects.update_or_create(rule=rule, day=day,
                defaults={"due_at": due, "rule_version": version, "state": "failed", "error": last_error})
    # Revisit today's not-yet-due slot, but advance past fully inspected old days.
    # This also lets one-day batches make progress after a long offline interval.
    rule.cursor_on = min(inspected + timedelta(days=1), today) if inspected is not None else first
    rule.last_checked_at = now
    rule.last_error = last_error or rule.occurrences.filter(state="failed").values_list("error", flat=True).first() or ""
    rule.save(update_fields=["cursor_on", "last_checked_at", "last_error", "updated_at"])
    return {"created": created, "errors": errors}


def catch_up_room(room_id, *, now=None, max_days=366, force=False):
    """Shared by the worker and a room-entry catch-up hook; no browser is required."""
    from care.services.automatic_worker import run_cycle

    return run_cycle(room_id=room_id, now=now, max_days=max_days, force=force)


@transaction.atomic
def sync_timezone_automation(member, *, now=None):
    """A shared timezone edit changes future schedules without re-dating old runs."""
    member = services.fresh_member(member)
    services.require_manager(member)
    now = now or timezone.now()
    today = now.astimezone(ZoneInfo(member.room.timezone)).date()
    for rule in AutomaticRecordRule.objects.select_for_update().filter(room=member.room):
        latest = rule.versions.last()
        if not latest or latest.snapshot.get("schedule", {}).get("timezone") == member.room.timezone:
            continue
        snap = deepcopy(latest.snapshot)
        snap["schedule"]["timezone"] = member.room.timezone
        rule.version += 1
        rule.last_checked_at = None
        if rule.cursor_on:
            rule.cursor_on = min(rule.cursor_on, today)
        rule.save(update_fields=["version", "last_checked_at", "cursor_on", "updated_at"])
        AutomaticRuleVersion.objects.create(rule=rule, number=rule.version, effective_at=now, snapshot=snap)


@transaction.atomic
def sync_routine_automation(routine, member, *, now=None):
    """Call after routine edits so scheduled history retains its original settings."""
    member = services.fresh_member(member)
    services.require_manager(member)
    now = now or timezone.now()
    # The room lock protects related edits; lock only the rule row because
    # PostgreSQL cannot FOR UPDATE the nullable preset side of the outer join.
    for rule in AutomaticRecordRule.objects.select_for_update(of=("self",)).filter(room=member.room, item__routine=routine).select_related("item__routine__room", "item__preset"):
        latest = rule.versions.last()
        if not latest:
            continue
        snap = deepcopy(latest.snapshot)
        snap["schedule"] = _schedule(rule.item)
        if rule.item.preset_id and str(rule.item.preset_id) != snap.get("preset", {}).get("id") and rule.enabled:
            snap = _fixed_snapshot(member, rule.item, rule.item.preset, at=now)
        snap["enabled"] = rule.enabled
        if snap == latest.snapshot:
            continue
        rule.version += 1
        rule.last_checked_at = None
        rule.save(update_fields=["version", "last_checked_at", "updated_at"])
        AutomaticRuleVersion.objects.create(rule=rule, number=rule.version, effective_at=now, snapshot=snap)


@transaction.atomic
def sync_preset_automation(preset, member, *, now=None):
    """Preserve old snapshots while a shared preset changes future automatic values."""
    member = services.fresh_member(member)
    services.require_manager(member)
    now = now or timezone.now()
    for rule in AutomaticRecordRule.objects.select_for_update(of=("self",)).filter(room=member.room, enabled=True).select_related("item__routine__room"):
        latest = rule.versions.last()
        if not latest or latest.snapshot.get("preset", {}).get("id") != str(preset.pk):
            continue
        if not preset.active:
            snap = deepcopy(latest.snapshot)
            snap["enabled"] = False
            rule.enabled = False
            rule.last_error = "프리셋을 꺼서 자동 기록도 멈췄어요."
        else:
            snap = _fixed_snapshot(member, rule.item, preset, at=now)
            overrides = latest.snapshot.get("overrides", {})
            if overrides:
                shadow = Activity(room=member.room, module=rule.item.module, author=member, occurred_at=now,
                    payload=deepcopy(snap["payload"]), nutrition=deepcopy(snap.get("nutrition", {})), note=snap.get("note", ""), status="done")
                snap.update(_updated_values(member, shadow, overrides))
                snap["overrides"] = deepcopy(overrides)
        rule.version += 1
        rule.last_checked_at = None
        rule.save(update_fields=["version", "enabled", "last_error", "last_checked_at", "updated_at"])
        AutomaticRuleVersion.objects.create(rule=rule, number=rule.version, effective_at=now, snapshot=snap)


@transaction.atomic
def sync_product_automation(product, member, *, now=None):
    """Product corrections affect future records, never overwrite historical nutrition."""
    from care.inventory.supplies import USES
    member = services.fresh_member(member)
    services.require_manager(member)
    now = now or timezone.now()
    for rule in AutomaticRecordRule.objects.select_for_update(of=("self",)).filter(room=member.room, enabled=True).select_related("item"):
        latest = rule.versions.last()
        if not latest or latest.snapshot.get("payload", {}).get("product_id") != str(product.pk):
            continue
        snap = deepcopy(latest.snapshot)
        payload, module = snap["payload"], snap["module"]
        categories = (module, "both") if module in ("meal", "treat") else USES.get(module, ())
        try:
            if not product.active or product.category not in categories:
                raise ValidationError("제품 설정이 바뀌어 자동 기록을 멈췄어요.")
            binding = product_binding(product)
            if module in ("meal", "treat"):
                payload["food_name"] = product.name
                snap["nutrition"] = nutrition_values(payload, product_snapshot(product))
                stock = food_effect(payload, binding)
            else:
                payload["_supply"] = {"id": str(product.pk), "name": product.name, "brand": product.brand,
                                      "category": product.category, "version": product.version}
                stock = food_effect({"quantity": payload.get("used_quantity"), "unit": payload.get("used_unit")}, binding)
                if stock:
                    stock["basis"] = "used"
            if stock:
                payload["_stock"] = stock
            else:
                payload.pop("_stock", None)
        except ValidationError as exc:
            rule.enabled = False
            snap["enabled"] = False
            rule.last_error = " ".join(exc.messages)[:500]
        rule.version += 1
        rule.last_checked_at = None
        rule.save(update_fields=["version", "enabled", "last_error", "last_checked_at", "updated_at"])
        AutomaticRuleVersion.objects.create(rule=rule, number=rule.version, effective_at=now, snapshot=services.json_safe(snap))


def mark_individual_edit(activity, *, confirmed=False):
    """Call inside the normal record mutation transaction, after saving its version."""
    AutomaticOccurrence.objects.filter(activity=activity).update(individually_edited=True,
        **({"state": "confirmed"} if confirmed else {}))


def mark_suppressed(activity):
    AutomaticOccurrence.objects.filter(activity=activity).update(state="suppressed", individually_edited=True)


def occurrence_timezone(occurrence):
    """Use the original calendar of this occurrence after a shared timezone edit."""
    zone = occurrence.rule_version.snapshot.get("schedule", {}).get("timezone")
    return ZoneInfo(zone or occurrence.rule.room.timezone)


@transaction.atomic
def confirm_occurrence(member, occurrence_id, *, expected_version, actual_at=None):
    member = services.fresh_member(member)
    # An occurrence may have no activity. Keep that optional join readable while
    # locking the occurrence; all activity mutations share the room lock above.
    occurrence = AutomaticOccurrence.objects.select_for_update(of=("self",)).select_related("activity", "rule__room", "rule_version").get(
        pk=occurrence_id, rule__room=member.room)
    activity = occurrence.activity
    if not activity or activity.voided or not services.can_edit_record(member, activity):
        raise PermissionDenied("이 기록을 확인할 권한이 없어요.")
    services.require_module(member, activity.module)
    if occurrence.state == "confirmed":
        if actual_at is not None and actual_at != activity.occurred_at:
            raise services.Conflict("이미 다른 시각으로 확인한 기록이에요.")
        return activity
    if activity.version != expected_version:
        raise services.Conflict("기록이 바뀌었어요. 최신 내용을 확인해 주세요.")
    at = actual_at or timezone.now()
    if timezone.is_naive(at) or at > timezone.now() + timedelta(minutes=1) or at.astimezone(occurrence_timezone(occurrence)).date() != occurrence.day:
        raise ValidationError("실제로 한 날짜와 시각을 확인해 주세요.")
    before = activity_snapshot(activity)
    provenance = deepcopy(activity.payload.get("_provenance", {}))
    provenance.update(source="confirmed", time_basis="actual", confirmed_at=timezone.now().isoformat(), confirmed_by=str(member.pk))
    activity.payload = {**activity.payload, "_provenance": provenance}
    activity.occurred_at, activity.performer, activity.version = at, member, activity.version + 1
    activity.save(update_fields=["payload", "occurred_at", "performer", "version", "updated_at"])
    validate_inventory(member.room, viewer=member)
    occurrence.state, occurrence.individually_edited = "confirmed", True
    occurrence.save(update_fields=["state", "individually_edited", "updated_at"])
    ActivityRevision.objects.create(activity=activity, actor=member, before=before, after=activity_snapshot(activity), reason="자동 기록 확인")
    services.bump(member.room, member, "automatic.confirmed", {"activity_id": str(activity.pk)})
    return activity


def _updated_values(member, activity, changes):
    allowed = AUTOMATIC_FIELDS.get(activity.module, ())
    if not changes or set(changes) - set(allowed):
        raise ValidationError("이 자동 기록에서 변경할 수 없는 항목이에요.")
    if activity.module == "water" and activity.payload.get("kind") == "measured":
        raise ValidationError("마신 양을 확인한 기록은 그 기록에서 직접 수정해 주세요.")
    data = {**activity.payload, "client_key": str(activity.client_key), "version": activity.version,
            "occurred_at": activity.occurred_at.isoformat(), "status": activity.status,
            "note": activity.note, "performer": str(activity.performer_id or ""),
            "product": activity.payload.get("product_id") or "", **changes}
    form = RecordForm(data, room=member.room, module=activity.module, member=member, instance=activity, simple=True, catalogue_picker=False)
    if not form.is_valid():
        raise ValidationError(_errors(form))
    payload = form.cleaned_payload()
    for key, value in activity.payload.items():
        if key.startswith("_") and key not in payload:
            payload[key] = deepcopy(value)
    if activity.module in ("meal", "treat") and payload.get("quantity") is None:
        raise ValidationError("자동 기록할 양은 비워 둘 수 없어요.")
    if activity.module == "water" and payload.get("kind") not in ("replace", "refill"):
        raise ValidationError("자동 기록을 마신 양 기록으로 바꿀 수 없어요.")
    product = form.cleaned_data.get("product")
    same_product = str(getattr(product, "pk", "") or "") == str(activity.payload.get("product_id") or "")
    if activity.module in ("meal", "treat") and activity.payload.get("consumed") is not None:
        if not same_product or payload.get("unit") != activity.payload.get("unit"):
            raise ValidationError("먹은 양이 있는 기록의 제품·단위는 그 기록에서 직접 수정해 주세요.")
    binding = activity.payload.get("_stock") if same_product else product_binding(product)
    nutrition = deepcopy(activity.nutrition)
    if activity.module in ("meal", "treat"):
        source = activity.nutrition.get("snapshot") if same_product else product_snapshot(product) if product else None
        if source:
            payload["food_name"] = source["name"]
        nutrition = nutrition_values(payload, source)
        stock = food_effect(payload, binding)
    elif activity.module in ("hygiene", "cleaning"):
        stock = food_effect({"quantity": payload.get("used_quantity"), "unit": payload.get("used_unit")}, binding)
        if stock:
            stock["basis"] = "used"
        if not same_product:
            if product:
                payload["_supply"] = {"id": str(product.pk), "name": product.name, "brand": product.brand,
                                      "category": product.category, "version": product.version}
            else:
                payload.pop("_supply", None)
    else:
        stock = None
    if stock:
        payload["_stock"] = stock
    else:
        payload.pop("_stock", None)
    return services.json_safe({"payload": payload, "nutrition": nutrition, "note": activity.note})


def _signature(batch):
    return signing.dumps({"id": str(batch.pk), "room": str(batch.room_id), "actor": str(batch.actor_id),
                          "hash": batch.request_hash}, salt=PREVIEW_SALT)


def _change_text(module, payload, nutrition, changes):
    fields = {field.key: field for field in MODULES[module].fields}
    parts = []
    for key in changes:
        if key == "product":
            label, value = "제품", (nutrition.get("snapshot") or payload.get("_supply") or {}).get("name") or "제품 연결 없음"
        else:
            spec = fields.get(key)
            label = spec.label if spec else {"used_quantity": "물품 사용량", "used_unit": "사용 단위"}.get(key, key)
            value = payload.get(key)
            if spec and spec.kind == "choice":
                value = dict(spec.choices).get(str(value), value)
            if value in (None, ""):
                value = "미입력"
        parts.append(f"{label}: {value}")
    return " · ".join(parts)


@transaction.atomic
def preview_bulk(member, rule_id, *, start, end, changes, include_modified=False,
                 update_future=False, request_token=None, reason="자동 기록 값 바로잡기", now=None):
    member = services.fresh_member(member)
    services.require_manager(member)
    now = now or timezone.now()
    today = now.astimezone(ZoneInfo(member.room.timezone)).date()
    if start > end or (end-start).days > 3660:
        raise ValidationError("수정할 기간을 다시 골라 주세요.")
    rule = AutomaticRecordRule.objects.select_for_update(of=("self",)).select_related("item").get(pk=rule_id, room=member.room)
    services.require_module(member, rule.item.module)
    # A timezone change can put an already generated occurrence's original date
    # ahead of the room's new local date. It is still a past, editable occurrence.
    if end > today and not rule.occurrences.filter(day__gte=end, due_at__lte=now).exists():
        raise ValidationError("수정할 기간을 다시 골라 주세요.")
    request_token = uuid.UUID(str(request_token)) if request_token else uuid.uuid4()
    request = services.json_safe({"rule": str(rule.pk), "start": start, "end": end, "changes": changes,
                                 "include_modified": bool(include_modified), "update_future": bool(update_future), "reason": reason})
    digest = _digest(request)
    prior = AutomaticBulkEdit.objects.filter(room=member.room, request_token=request_token).first()
    if prior:
        if prior.actor_id != member.pk or prior.request_hash != digest:
            raise services.Conflict("같은 요청 번호로 다른 수정을 제출할 수 없어요.")
        return prior, _signature(prior)
    rows, excluded = [], 0
    occurrences = rule.occurrences.select_related("activity").filter(day__range=(start, end)).order_by("day", "id")
    for occurrence in occurrences:
        activity = occurrence.activity
        if not activity or activity.voided or occurrence.state not in ("generated", "confirmed"):
            excluded += 1
            continue
        modified = (occurrence.individually_edited or activity.version != occurrence.generated_activity_version
                    or activity.payload.get("_provenance", {}).get("source") != "automatic")
        if modified and not include_modified:
            excluded += 1
            continue
        if not services.can_edit_record(member, activity):
            raise PermissionDenied("수정할 수 없는 기록이 포함돼 있어요.")
        after = _updated_values(member, activity, changes)
        rows.append({"id": str(activity.pk), "occurrence_id": str(occurrence.pk), "version": activity.version,
                     "digest": _digest(activity_snapshot(activity)), "day": occurrence.day.isoformat(),
                     "modified": modified, "before_text": _change_text(activity.module, activity.payload, activity.nutrition, changes),
                     "after_text": _change_text(activity.module, after["payload"], after["nutrition"], changes), "after": after})
    latest = rule.versions.last()
    future = None
    if update_future:
        if not latest or "payload" not in latest.snapshot:
            raise ValidationError("먼저 자동 기록에 쓸 프리셋을 정해 주세요.")
        future = deepcopy(latest.snapshot)
        shadow = Activity(room=member.room, module=rule.item.module, author=member, occurred_at=now,
                          payload=deepcopy(future["payload"]), nutrition=deepcopy(future.get("nutrition", {})),
                          note=future.get("note", ""), status="done")
        future.update(_updated_values(member, shadow, changes))
        future["overrides"] = {**future.get("overrides", {}), **services.json_safe(changes)}
    if not rows and future is None:
        raise ValidationError("선택한 조건에서 수정할 자동 기록이 없어요.")
    preview = {**request, "rule_version": rule.version, "room_revision": member.room.revision,
               "rows": rows, "count": len(rows), "excluded": excluded, "future": future,
               "change_labels": [{"label": {f.key: f.label for f in MODULES[rule.item.module].fields}.get(key, {"product": "제품", "used_quantity": "물품 사용량", "used_unit": "사용 단위"}.get(key, key))} for key in changes],
               "future_before": _change_text(rule.item.module, latest.snapshot["payload"], latest.snapshot.get("nutrition", {}), changes) if future else "",
               "future_after": _change_text(rule.item.module, future["payload"], future.get("nutrition", {}), changes) if future else ""}
    batch = AutomaticBulkEdit.objects.create(room=member.room, rule=rule, actor=member,
        request_token=request_token, request_hash=digest, preview=preview, expires_at=now+timedelta(minutes=30))
    return batch, _signature(batch)


@transaction.atomic
def apply_bulk(member, signed_preview, *, now=None):
    member = services.fresh_member(member)
    services.require_manager(member)
    now = now or timezone.now()
    try:
        signed = signing.loads(signed_preview, salt=PREVIEW_SALT)
    except signing.BadSignature as exc:
        raise ValidationError("변경 미리보기를 다시 확인해 주세요.") from exc
    if signed.get("room") != str(member.room_id) or signed.get("actor") != str(member.pk):
        raise PermissionDenied("이 미리보기를 적용할 권한이 없어요.")
    batch = AutomaticBulkEdit.objects.select_for_update(of=("self",)).select_related("rule__item").filter(
        pk=signed.get("id"), room=member.room, actor=member).first()
    if not batch:
        raise services.Conflict("이 미리보기를 찾을 수 없어요. 변경 내용을 다시 확인해 주세요.")
    if batch.request_hash != signed.get("hash"):
        raise services.Conflict("미리보기 내용이 달라졌어요.")
    services.require_module(member, batch.rule.item.module)
    if batch.applied_at:
        return batch.result
    rule = AutomaticRecordRule.objects.select_for_update().get(pk=batch.rule_id)
    preview = batch.preview
    if batch.expires_at < now or rule.version != preview["rule_version"] or member.room.revision != preview["room_revision"]:
        raise services.Conflict("미리보기 이후 기록이나 설정이 바뀌었어요. 변경 내용을 다시 확인해 주세요.")
    rows = preview["rows"]
    # All room writes share the room lock. Read and lock participants in batches
    # so a long correction retains the same checked versions and revision history.
    records = Activity.objects.select_for_update().filter(room=member.room).in_bulk(row["id"] for row in rows)
    occurrences = AutomaticOccurrence.objects.select_for_update().filter(rule=rule).in_bulk(row["occurrence_id"] for row in rows)
    activities, generated, revisions = [], [], []
    write_fields = {"payload"}
    changed_at = timezone.now()
    for row in rows:
        activity = records.get(uuid.UUID(row["id"]))
        occurrence = occurrences.get(uuid.UUID(row["occurrence_id"]))
        if not activity or not occurrence or occurrence.activity_id != activity.pk or activity.voided or activity.version != row["version"]:
            raise services.Conflict("수정할 기록이 바뀌었어요. 다시 미리 보기를 눌러 주세요.")
        before = activity_snapshot(activity)
        if _digest(before) != row["digest"]:
            raise services.Conflict("수정할 기록이 바뀌었어요. 다시 미리 보기를 눌러 주세요.")
        if not services.can_edit_record(member, activity):
            raise PermissionDenied("수정할 수 없는 기록이 포함돼 있어요.")
        after = row["after"]
        if activity.nutrition != after["nutrition"]:
            write_fields.add("nutrition")
        if activity.note != after["note"]:
            write_fields.add("note")
        activity.payload, activity.nutrition, activity.note = deepcopy(after["payload"]), deepcopy(after["nutrition"]), after["note"]
        provenance = activity.payload.setdefault("_provenance", {})
        provenance["bulk_revision"] = {"id": str(batch.pk), "at": now.isoformat(), "actor": str(member.pk)}
        activity.version += 1
        activity.updated_at = changed_at
        activities.append(activity)
        if not row["modified"]:
            occurrence.generated_activity_version, occurrence.updated_at = activity.version, changed_at
            generated.append(occurrence)
        revisions.append(ActivityRevision(activity=activity, actor=member, before=before,
                         after=activity_snapshot(activity), reason=preview["reason"][:300]))
    Activity.objects.bulk_update(activities, sorted(write_fields), batch_size=100)
    # All rows advance one version at the same instant, regardless of their prior versions.
    Activity.objects.filter(pk__in=records).update(version=F("version") + 1, updated_at=changed_at)
    AutomaticOccurrence.objects.bulk_update(generated, ["generated_activity_version", "updated_at"], batch_size=100)
    ActivityRevision.objects.bulk_create(revisions, batch_size=100)
    changed = [str(activity.pk) for activity in activities]
    # The ledger is derived from the original records. Validate the entire new history once.
    validate_inventory(member.room)
    if preview["future"] is not None:
        rule.version += 1
        rule.last_checked_at = None
        rule.save(update_fields=["version", "last_checked_at", "updated_at"])
        AutomaticRuleVersion.objects.create(rule=rule, number=rule.version, effective_at=now,
                                            snapshot=deepcopy(preview["future"]))
    result = {"count": len(changed), "ids": changed, "future_updated": preview["future"] is not None,
              "start": preview["start"], "end": preview["end"]}
    services.bump(member.room, member, "automatic.bulk_corrected", {"batch_id": str(batch.pk), **result})
    batch.result, batch.applied_at = result, now
    batch.save(update_fields=["result", "applied_at"])
    return result
