"""Account closure, room recovery and atomic ownership changes."""

import hashlib
import uuid

from django.conf import settings
from django.contrib.auth import SESSION_KEY, get_user_model
from django.contrib.sessions.models import Session
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from care.models import (
    ActionReceipt,
    AutomaticBulkEdit,
    AutomaticRecordRule,
    AutomaticRuleVersion,
    Invitation,
    Membership,
    NoticeDismissal,
    Room,
    Routine,
    RoutineVersion,
)
from care.services.access import fresh_member, require_owner
from care.services.common import Conflict, bump, local_date
from care.services.routines import routine_snapshot


def editable_account(user):
    if settings.PUBLIC_DEMO or not getattr(user, "is_authenticated", False) or not user.is_active:
        raise PermissionDenied("로그인한 계정에서만 사용할 수 있어요.")


def lock_user(user):
    live = get_user_model().objects.select_for_update().filter(pk=user.pk, is_active=True).first()
    if not live:
        raise PermissionDenied("계정 상태가 바뀌었어요. 다시 로그인해 주세요.")
    return live


def memberships_for(user):
    return Membership.objects.filter(user=user).select_related("room").order_by("room_id")


def impact_signature(rows):
    signature = "|".join(
        f"{m.pk},{m.room_id},{m.role},{int(m.active)},{m.room.owner_id},{m.room.archived_at}"
        for m in rows
    )
    return hashlib.sha256(signature.encode()).hexdigest()


@transaction.atomic
def transfer_owner(actor, target_id, revision, confirmation):
    editable_account(actor.user)
    # User links take the user lock before room locks, including account closure.
    candidate = Membership.objects.filter(room_id=actor.room_id, pk=target_id).values_list("user_id", flat=True).first()
    linked = set(get_user_model().objects.select_for_update().filter(
        pk__in=[actor.user_id, candidate], is_active=True).order_by("pk").values_list("pk", flat=True))
    if actor.user_id not in linked:
        raise PermissionDenied("계정 상태가 바뀌었어요. 다시 로그인해 주세요.")
    actor = fresh_member(actor)
    require_owner(actor)
    target = Membership.objects.filter(room=actor.room, pk=target_id, active=True).first()
    if target is None or target.pk == actor.pk or target.user_id is None or target.user_id not in linked:
        raise Conflict("현재 참여 중인 다른 계정 구성원을 다시 선택해 주세요.")
    if revision != str(actor.room.revision):
        raise Conflict("공간이 바뀌었어요. 새 화면에서 대상과 내용을 다시 확인해 주세요.")
    if confirmation != actor.room.name + " 이전":
        raise ValidationError("반려동물 이름 뒤에 ' 이전'을 붙여 주세요.")
    actor.role = "admin"
    actor.save(update_fields=["role"])
    target.role = "owner"
    target.save(update_fields=["role"])
    actor.room.owner_id = target.user_id
    actor.room.settings_version = F("settings_version") + 1
    actor.room.save(update_fields=["owner", "settings_version"])
    Invitation.objects.filter(room=actor.room, revoked=False).update(revoked=True)
    bump(actor.room, actor, "room.owner.transferred", {"successor": str(target.pk)})


@transaction.atomic
def restore_room(user, room_id, revision, confirmation):
    editable_account(user)
    user = lock_user(user)
    room = Room.objects.select_for_update().filter(pk=room_id, owner=user).first()
    if not room:
        raise PermissionDenied("방장만 복구할 수 있어요.")
    member = Membership.objects.filter(room=room, user=user, role="owner", active=True).first()
    if not member:
        raise PermissionDenied("방장만 복구할 수 있어요.")
    if room.archived_at is None or str(room.revision) != revision:
        raise Conflict("보관 상태가 바뀌었어요. 계정 관리에서 다시 확인해 주세요.")
    if confirmation != room.name + " 복구":
        raise ValidationError("반려동물 이름 뒤에 ' 복구'를 붙여 주세요.")
    # Older archived rooms also have no explicit pause in their rule history.
    # Insert both boundaries so catch-up never invents records during storage.
    restored_at = timezone.now()
    for rule in AutomaticRecordRule.objects.filter(room=room, enabled=True):
        last = rule.versions.last()
        if last is None:
            continue
        AutomaticRuleVersion.objects.create(rule=rule, number=rule.version + 1,
            effective_at=room.archived_at, snapshot={**last.snapshot, "enabled": False})
        rule.version += 2
        rule.last_checked_at = None
        rule.save(update_fields=["version", "last_checked_at", "updated_at"])
        AutomaticRuleVersion.objects.create(rule=rule, number=rule.version,
            effective_at=restored_at, snapshot=last.snapshot)
    room.archived_at = None
    room.save(update_fields=["archived_at"])
    bump(room, member, "room.restored")
    return room


@transaction.atomic
def close_account(user, signature, confirmation):
    editable_account(user)
    user = lock_user(user)
    if confirmation != "계정 탈퇴":
        raise ValidationError("확인 문구 '계정 탈퇴'를 정확히 적어 주세요.")
    room_ids = list(Membership.objects.filter(user=user).values_list("room_id", flat=True))
    list(Room.objects.select_for_update().filter(pk__in=room_ids).order_by("pk").values_list("pk", flat=True))
    rows = list(memberships_for(user))
    if Room.objects.filter(owner=user).exists():
        raise Conflict("방장인 공간이 남아 있어요. 방장을 이전하거나 공간을 직접 삭제해 주세요.")
    if signature != impact_signature(rows):
        raise Conflict("참여 공간이 바뀌었어요. 탈퇴 영향을 다시 확인해 주세요.")
    for member in rows:
        Invitation.objects.filter(created_by=member, revoked=False).update(revoked=True)
        NoticeDismissal.objects.filter(member=member).delete()
        ActionReceipt.objects.filter(actor=member).delete()
        AutomaticBulkEdit.objects.filter(actor=member, applied_at__isnull=True).delete()
        for routine in Routine.objects.filter(assignee=member):
            routine.assignee = None
            routine.version += 1
            routine.save(update_fields=["assignee", "version"])
            RoutineVersion.objects.create(routine=routine, effective_on=local_date(member.room),
                                          snapshot=routine_snapshot(routine))
        for rule in AutomaticRecordRule.objects.filter(configured_by=member, enabled=True):
            last = rule.versions.last()
            rule.enabled, rule.version = False, rule.version + 1
            rule.last_error = "설정한 구성원이 탈퇴했어요. 관리자가 다시 켜 주세요."
            rule.save(update_fields=["enabled", "version", "last_error", "updated_at"])
            if last:
                AutomaticRuleVersion.objects.create(rule=rule, number=rule.version,
                    effective_at=timezone.now(), snapshot={**last.snapshot, "enabled": False})
        member.user = None
        member.guest_key = uuid.uuid4()
        member.display_name = "탈퇴한 구성원"
        member.role = "guest"
        member.active = False
        member.notices_enabled = False
        member.muted_notice_types = []
        member.save(update_fields=["user", "guest_key", "display_name", "role", "active",
                                   "notices_enabled", "muted_notice_types"])
        bump(member.room, member, "member.account.closed")
    # Django's database sessions embed the account id in signed session data.
    # Delete only this user's sessions, in bounded batches, without logging them.
    session_keys = []
    for session in Session.objects.only("session_key", "session_data").iterator(chunk_size=500):
        if session.get_decoded().get(SESSION_KEY) == str(user.pk):
            session_keys.append(session.pk)
            if len(session_keys) == 100:
                Session.objects.filter(pk__in=session_keys).delete()
                session_keys.clear()
    if session_keys:
        Session.objects.filter(pk__in=session_keys).delete()
    user.delete()
