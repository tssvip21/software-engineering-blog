"""Restore one cancelled activity under the same lock and ledger as cancellation."""
from datetime import date

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import Http404

from care import services
from care.inventory.supplies import require_record_access
from care.models import Activity, ActivityRevision, AutomaticOccurrence, RoutineRun
from care.services.records import activity_snapshot
from care.services.products import validate_inventory


def cancellation_slot(activity):
    row = RoutineRun.objects.filter(activity=activity).values("item_id", "date").first()
    if row:
        return {"item_id": str(row["item_id"]), "date": row["date"].isoformat()}
    return None


@transaction.atomic
def recover(member, pk, expected):
    member = services._lock_member(member)
    row = Activity.objects.select_for_update().filter(room=member.room, pk=pk).first()
    if row is None:
        raise Http404
    require_record_access(member, row)
    if not services.can_edit_record(member, row):
        raise PermissionDenied
    if not row.voided or row.version != expected:
        raise services.Conflict("다른 요청에서 기록이 바뀌었어요. 최신 상태를 확인해 주세요.")
    if row.status == "active" and Activity.objects.filter(
            room=member.room, author_id=row.author_id, module=row.module, status="active", voided=False).exists():
        raise services.Conflict("같은 활동이 이미 진행 중이에요. 진행 중인 기록을 확인해 주세요.")
    revision = row.revisions.order_by("-created_at", "-pk").first()
    occurrence = AutomaticOccurrence.objects.filter(activity=row, rule__room=member.room).first()
    after = revision.after if revision and isinstance(revision.after, dict) else {}
    if "recovery_slot" in after:
        anchor = after["recovery_slot"]
    elif occurrence:
        anchor = {"item_id": str(occurrence.rule.item_id), "date": occurrence.day.isoformat()}
    else:
        marker = row.payload.get("_schedule") or {}
        key = marker.get("item_id") or marker.get("routine_item")
        anchor = {"item_id": key, "date": marker.get("date")} if key else None
        if not anchor:
            from zoneinfo import ZoneInfo
            day = row.occurred_at.astimezone(ZoneInfo(member.room.timezone)).date()
            if RoutineRun.objects.filter(item__routine__room=member.room, item__module=row.module, date=day).exists():
                raise services.Conflict("이전 기록과 연결된 루틴 일정을 확인할 수 없어 복원할 수 없어요.")
    if anchor:
        try:
            slot = RoutineRun.objects.select_for_update().get(
                item_id=anchor["item_id"], item__module=row.module, item__routine__room=member.room,
                date=date.fromisoformat(anchor["date"]))
        except (RoutineRun.DoesNotExist, KeyError, TypeError, ValueError, ValidationError):
            raise services.Conflict("원래 연결된 루틴 일정을 확인할 수 없어요.") from None
        if slot.activity_id or slot.skipped_at:
            raise services.Conflict("해당 루틴 일정이 이미 처리됐어요. 기존 기록을 확인해 주세요.")
        slot.activity = row
        slot.save(update_fields=["activity"])
    origin = (row.payload.get("_provenance") or {}).get("source")
    if origin in ("automatic", "confirmed"):
        if not occurrence or occurrence.state != "suppressed" or not anchor:
            raise services.Conflict("자동 기록의 원래 일정을 확인할 수 없어 복원할 수 없어요.")
        occurrence.state = "confirmed" if origin == "confirmed" else "generated"
        occurrence.individually_edited = True
        occurrence.save(update_fields=["state", "individually_edited", "updated_at"])
    before = activity_snapshot(row)
    row.voided, row.void_reason = False, ""
    row.version += 1
    row.save(update_fields=["voided", "void_reason", "version", "updated_at"])
    if row.module == "inventory" or row.payload.get("_stock"):
        validate_inventory(member.room, viewer=member)
    ActivityRevision.objects.create(activity=row, actor=member, before=before, after=activity_snapshot(row), reason="취소 복원")
    services.bump(member.room, member, "activity.restored", {"activity_id": str(row.pk)})
    return row
