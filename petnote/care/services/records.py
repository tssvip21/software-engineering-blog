"""Transactional record creation, revision and cancellation."""

import hashlib
import hmac
import json
from copy import deepcopy
from zoneinfo import ZoneInfo

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.utils import timezone

from care.inventory.ledger import movement
from care.models import Activity, ActivityRevision, Membership, Product, RoutineRun
from care.modules import MODULES, record_input_payload
from care.services.access import (
    _lock_member,
    can_edit_record,
    require_module,
)
from care.services.common import Conflict, bump, json_safe
from care.services.products import (
    nutrition_values,
    product_snapshot,
    validate_inventory,
)
from care.services.routines import require_routine_slot


DAILY_MODULE_LIMIT = 10


def check_daily_limit(room, module, occurred_at, existing=None, *, client_key=None):
    """Return a retry before enforcing the limit, under the caller's room lock."""
    from care.reporting.stats import bounds
    tz = ZoneInfo(room.timezone)
    day = occurred_at.astimezone(tz).date()
    if existing and existing.occurred_at.astimezone(tz).date() == day:
        return
    lower, upper = bounds(room, day, day)
    rows = Activity.objects.filter(room=room, module=module, voided=False,
                                   occurred_at__gte=lower, occurred_at__lt=upper)
    tenth = rows.order_by().values("pk")[DAILY_MODULE_LIMIT - 1:DAILY_MODULE_LIMIT]
    if client_key is None:
        full = tenth.exists()
    else:
        # Fetch at most two rows in the existing idempotency lookup.
        matches = Activity.objects.filter(room=room).filter(Q(client_key=client_key) | Q(pk__in=tenth)).order_by()
        for row in matches:
            if row.client_key == client_key:
                return row
        full = bool(matches)
    if full:
        raise ValidationError(
            f"{day.month}월 {day.day}일 {MODULES[module].name} 기록은 하루 {DAILY_MODULE_LIMIT}회까지 가능해요. "
            "기존 기록을 수정하거나 취소해 주세요.", code="daily_module_limit")


def replay_change_notice(record, saved_version=1):
    """Explain a successful write without claiming its original state still holds."""
    if record.voided:
        return "앞서 저장한 기록은 이후 취소됐어요."
    if record.version != saved_version:
        return "앞서 저장한 기록이 이후 변경됐어요. 최신 내용을 확인해 주세요."
    return ""


def activity_snapshot(activity):
    return json_safe({"module": activity.module, "occurred_at": activity.occurred_at, "ended_at": activity.ended_at,
                      "status": activity.status, "payload": activity.payload, "nutrition": activity.nutrition,
                      "note": activity.note, "performer_id": activity.performer_id, "voided": activity.voided,
                      "void_reason": activity.void_reason, "version": activity.version})




@transaction.atomic
def save_activity(member, module, form, activity_id=None):
    member = _lock_member(member)
    return _save_activity_locked(member, module, form, activity_id)


def _save_activity_locked(member, module, form, activity_id=None):
    """Save under the caller's room lock and atomic error boundary.

    Callers acquire _lock_member in their own atomic block and let save errors escape that
    block; a receipt failure must roll back the activity and its audit together.
    Module, performer, product, record-version and stock checks remain live.
    """
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("Saving an activity requires an active transaction.")
    require_module(member, module, adding=activity_id is None)
    if not form.is_valid():
        raise ValidationError("입력값을 확인해 주세요.")
    # The preference can also change between validation and acquiring the room lock.
    if form.room.timezone != member.room.timezone:
        raise Conflict(form.timezone_conflict)
    data, payload = form.cleaned_data, form.cleaned_payload()
    if module == "inventory":
        from care.inventory.supplies import require_record_access
        # A validated form can outlive a privacy change in another request.
        # Recheck its target while holding the same room lock as that change.
        require_record_access(member, Activity(room=member.room, module=module, payload=payload))
    activity = None
    before = {}
    repairing_id = None
    if activity_id:
        activity = Activity.objects.select_for_update().filter(pk=activity_id, room=member.room, module=module).first()
        if activity is None:
            raise Http404()
        if not can_edit_record(member, activity):
            raise PermissionDenied("직접 작성한 기록만 수정할 수 있어요.")
        if activity.voided:
            raise Conflict("취소한 기록은 수정할 수 없어요. 필요한 내용은 새 기록으로 남겨 주세요.")
        if activity.version != data.get("version"):
            raise Conflict("다른 사람이 기록을 수정했어요. 새로고침해서 최신 내용을 먼저 확인해 주세요.")
        before = activity_snapshot(activity)
        if member.can_manage and movement(activity)[1]:
            repairing_id = activity.pk
        from care.services.record_visibility import shared_record_text
        stored = record_input_payload(module, activity.payload)
        shown, shown_note = shared_record_text(member, module, stored, activity.note, recorded_at=activity.created_at)
        # A guest editing an unrelated field keeps the hidden routine defaults intact.
        if shown_note != activity.note and data.get("note", "") == shown_note:
            data = {**data, "note": activity.note}
        if stored.get("routine_title") != shown.get("routine_title") and payload.get("routine_title") == shown.get("routine_title"):
            payload["routine_title"] = stored["routine_title"]
        activity.payload = stored
        if data.get('confirm_performed') and activity.payload.get('_provenance', {}).get('source') == 'automatic':
            provenance = deepcopy(activity.payload['_provenance'])
            provenance.update(source='confirmed', time_basis='actual', confirmed_at=timezone.now().isoformat(), confirmed_by=str(member.pk))
            payload['_provenance'] = provenance
    performer = data.get("performer")
    if performer:
        valid_performer = member if performer.pk == member.pk else Membership.objects.filter(pk=performer.pk, room=member.room).first()
        if valid_performer is None or (not valid_performer.active and (activity is None or activity.performer_id != performer.pk)):
            raise ValidationError("함께하는 사람 중에서 담당자를 골라 주세요.")
    raw = json_safe({"module": module, "payload": payload, "status": data["status"], "occurred_at": data["occurred_at"],
                     "ended_at": data.get("ended_at"), "performer": performer.pk if performer else None, "note": data.get("note", ""),
                     "routine_item": data.get("routine_item"), "routine_date": data.get("routine_date")})
    fingerprint = hashlib.sha256(json.dumps(raw, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    duplicate = check_daily_limit(member.room, module, data["occurred_at"], activity,
                                  client_key=data["client_key"] if activity is None else None)
    if activity is None:
        if duplicate:
            if duplicate.author_id == member.pk and duplicate.module == module and hmac.compare_digest(duplicate.fingerprint, fingerprint):
                from care.inventory.supplies import require_record_access
                require_record_access(member, duplicate)
                return duplicate, False
            raise Conflict("이미 저장한 내용과 달라요. 입력창을 새로 열어 기록해 주세요.")
    if module=='inventory' and payload.get('_package'):
        pack=payload['_package']
        from care.inventory.supplies import historical_package
        previous_pack = historical_package(activity.payload) if activity else None
        historical = previous_pack and previous_pack['product_id'] == pack['product_id']
        if not historical:
            product=Product.objects.select_for_update().get(pk=pack['product_id'],room=member.room)
            if product.version!=pack['version']:
                raise Conflict('포장 정보가 바뀌었어요. 입력창을 다시 열어 용량을 확인해 주세요.')
    slot = None
    if not activity and data.get("routine_item"):
        if data["status"] == "planned":
            raise ValidationError("예정만 적은 기록으로는 루틴을 완료할 수 없어요.")
        item = require_routine_slot(member, data["routine_item"], data.get("routine_date"), module)
        if data["occurred_at"].astimezone(ZoneInfo(member.room.timezone)).date() != data["routine_date"]:
            raise ValidationError("활동한 날짜와 루틴 날짜를 맞춰 주세요.")
        slot, _ = RoutineRun.objects.get_or_create(item=item, date=data["routine_date"])
        if slot.activity_id and not slot.activity.voided:
            raise Conflict("이미 완료 기록이 연결돼 있어요. 기존 기록을 먼저 확인해 주세요.")
    elif activity:
        existing_run = RoutineRun.objects.filter(activity=activity).first()
        if existing_run:
            from care.models import AutomaticOccurrence
            from care.services.automation import occurrence_timezone
            occurrence = AutomaticOccurrence.objects.select_related("rule_version").filter(activity=activity).first()
            slot_timezone = occurrence_timezone(occurrence) if occurrence else ZoneInfo(member.room.timezone)
            if data["status"] == "planned" or data["occurred_at"].astimezone(slot_timezone).date() != existing_run.date:
                raise ValidationError("루틴에 연결한 기록은 같은 날짜의 진행 중 또는 완료 상태여야 해요. 잘못 남긴 기록은 취소하고 다시 적어 주세요.")
    nutrition = {}
    if module in ("meal", "treat"):
        product = data.get("product")
        snapshot = None
        if product:
            product = Product.objects.filter(pk=product.pk, room=member.room).first()
            same_product = bool(product and activity and activity.payload.get("product_id") == str(product.pk))
            historical_food = same_product and product.category in ("meal", "treat", "both")
            if product is None or (product.category not in (module, "both") and not historical_food):
                raise ValidationError("이 기록에 사용할 수 있는 먹이 제품을 다시 선택해 주세요.")
            if not product.active and not same_product:
                raise ValidationError("사용 중인 제품을 선택해 주세요.")
            snapshot = activity.nutrition.get("snapshot") if same_product and not data.get("refresh_product") else product_snapshot(product)
            payload["food_name"] = snapshot["name"] if snapshot else product.name
        nutrition = nutrition_values(payload, snapshot)
        from care.inventory.ledger import food_effect, product_binding
        same_original_product = bool(activity and activity.payload.get("product_id") == payload.get("product_id"))
        # No retroactive stock link: old unbound entries remain unbound on correction.
        if same_original_product and not data.get("refresh_stock"):
            binding = activity.payload.get("_stock")
        else:
            binding = product_binding(product)
        effect = food_effect(payload, binding)
        if effect is None:
            payload.pop("_stock", None)
        else:
            payload["_stock"] = effect
    from care.inventory.supplies import apply_usage
    payload = apply_usage(member, module, data, payload, activity)
    creating = activity is None
    if creating:
        # The client key identifies the creation request throughout its life.
        activity = Activity(room=member.room, module=module, author=member, client_key=data["client_key"], fingerprint=fingerprint)
    else:
        activity.version += 1
    activity.payload, activity.nutrition = payload, nutrition
    activity.occurred_at, activity.ended_at = data["occurred_at"], data.get("ended_at")
    activity.status, activity.performer = data["status"], performer
    activity.note = data.get("note", "")
    activity.save()
    if not creating and payload.get('_provenance', {}).get('source') in ('automatic', 'confirmed'):
        from care.services.automation import mark_individual_edit
        mark_individual_edit(activity, confirmed=payload['_provenance']['source']=='confirmed')
    if module == "inventory" or payload.get("_stock") or record_input_payload(module, before.get("payload")).get("_stock"):
        validate_inventory(member.room, viewer=member, repairing_id=repairing_id)
    if slot:
        slot.activity = activity
        slot.skipped_at, slot.skip_note = None, ""
        slot.save(update_fields=["activity", "skipped_at", "skip_note"])
    reason = "기록 생성" if creating else data.get("edit_reason") or "내용 수정"
    ActivityRevision.objects.create(activity=activity, actor=member, before=before, after=activity_snapshot(activity), reason=reason)
    bump(member.room, member, "activity.created" if creating else "activity.updated", {"module": module, "activity_id": str(activity.pk)})
    return activity, True


@transaction.atomic
def cancel_activity(member, activity_id, version, reason):
    return _cancel_activity_locked(_lock_member(member), activity_id, version, reason)


def _cancel_activity_locked(member, activity_id, version, reason):
    activity = Activity.objects.select_for_update().filter(pk=activity_id, room=member.room).first()
    if activity is None:
        raise Http404()
    require_module(member, activity.module)
    if not can_edit_record(member, activity):
        raise PermissionDenied("직접 작성한 기록만 취소할 수 있어요.")
    if activity.voided:
        return activity
    if activity.version != version:
        raise Conflict("기록 내용이 바뀌었어요. 최신 내용을 확인한 뒤 취소해 주세요.")
    before = activity_snapshot(activity)
    repairing_id = activity.pk if member.can_manage and movement(activity)[1] else None
    activity.voided, activity.void_reason = True, reason.strip()
    if not activity.void_reason:
        raise ValidationError("취소 이유를 입력해 주세요.")
    activity.version += 1
    activity.save(update_fields=["voided", "void_reason", "version", "updated_at"])
    payload = record_input_payload(activity.module, activity.payload)
    if payload.get('_provenance', {}).get('source') in ('automatic', 'confirmed'):
        from care.services.automation import mark_suppressed
        mark_suppressed(activity)
    if activity.module == "inventory" or payload.get("_stock"):
        validate_inventory(member.room, viewer=member, repairing_id=repairing_id)
    from care.portability.recovery import cancellation_slot
    slot = cancellation_slot(activity)
    RoutineRun.objects.filter(activity=activity).update(activity=None, skipped_at=None, skip_note="")
    ActivityRevision.objects.create(activity=activity, actor=member, before=before, after={**activity_snapshot(activity), "recovery_slot": slot}, reason=activity.void_reason)
    bump(member.room, member, "activity.cancelled", {"activity_id": str(activity.pk)})
    return activity
