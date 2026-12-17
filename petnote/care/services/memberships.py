"""Invitations, membership roles and guest account linking."""

import hashlib
import secrets
import uuid
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import F
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from care.models import (
    ActionReceipt,
    Activity,
    ActivityRevision,
    AuditEvent,
    Invitation,
    Membership,
    NoticeDismissal,
    Room,
    Routine,
    RoutineVersion,
)
from care.services.access import fresh_member, guest_identity, my_memberships, require_owner
from care.services.accounts import lock_user
from care.services.common import Conflict, bump, local_date
from care.services.routines import routine_snapshot


INVITATION_REPLACE_TITLE = "기존 초대 링크가 있습니다."
INVITATION_REPLACE_BODY = "기존 링크를 끄고 새 초대 링크를 만들까요?\n이미 참여한 구성원은 그대로 유지됩니다."
INVITATION_REPLACE_CANCEL = "취소"
INVITATION_REPLACE_CONFIRM = "끄고 새로 만들기"


class InvitationReplacementRequired(Conflict):
    def __init__(self, replace_key):
        self.replace_key = replace_key
        super().__init__(INVITATION_REPLACE_TITLE)


def active_invitations(room, now=None):
    return room.invitations.filter(revoked=False, expires_at__gt=now or timezone.now(),
                                   uses__lt=F("max_uses")).select_related("room")


def _replacement_key(member, active_ids):
    scope = ":".join((str(member.room_id), str(member.pk), *map(str, active_ids)))
    return salted_hmac("care.invitation.replacement", scope, algorithm="sha256").hexdigest()


@transaction.atomic
def create_invitation(member, hours, max_uses, *, request_token=None, replace_key=""):
    member = fresh_member(member)
    require_owner(member)
    if hours not in (1, 24, 168) or not 1 <= max_uses <= 100:
        raise ValidationError("초대 설정을 확인해 주세요.")
    if request_token:
        digest = hashlib.sha256(f"{hours}:{max_uses}".encode()).hexdigest()
        receipt = ActionReceipt.objects.filter(room=member.room, token=request_token).first()
        if receipt:
            if not receipt.matches(member, "invite.create", digest):
                raise Conflict("이미 처리한 요청이에요. 새로고침해 주세요.")
            return get_object_or_404(Invitation, room=member.room, pk=receipt.result["id"]), None
    # fresh_member holds the room lock. The database slot independently prevents
    # concurrent new issuances; legacy links remain valid until explicitly replaced.
    now = timezone.now()
    active_ids = list(active_invitations(member.room, now).order_by("pk").values_list("pk", flat=True))
    if active_ids:
        expected = _replacement_key(member, active_ids)
        if not isinstance(replace_key, str) or not constant_time_compare(replace_key, expected):
            raise InvitationReplacementRequired(expected)
        member.room.invitations.filter(pk__in=active_ids).update(revoked=True, issuance_slot=False)
    # An expired or exhausted link can still own the database slot without
    # being available to visitors. Keep its history; release only the slot.
    member.room.invitations.filter(issuance_slot=True).update(issuance_slot=False)
    token = secrets.token_urlsafe(32)
    invite = Invitation.objects.create(
        room=member.room, created_by=member, token_hash=hashlib.sha256(token.encode()).hexdigest(),
        expires_at=now + timedelta(hours=hours), max_uses=max_uses, issuance_slot=True,
    )
    bump(member.room, member, "invite.created", {
        "invite_id": str(invite.pk), "max_uses": max_uses,
        **({"replaced": len(active_ids)} if active_ids else {}),
    })
    if request_token:
        ActionReceipt.objects.create(room=member.room, actor=member, token=request_token,
                                     operation="invite.create", request_hash=digest, result={"id": str(invite.pk)})
    return invite, token


def get_invitation(token, lock=False, *, allow_exhausted=False, preview_for=None):
    if not isinstance(token, str) or not 32 <= len(token) <= 120:
        raise ValidationError("초대 링크를 확인해 주세요.")
    qs = Invitation.objects.select_related("room")
    invite = qs.filter(token_hash=hashlib.sha256(token.encode()).hexdigest()).first()
    if lock and invite is not None:
        # All room mutations take the room first. Locking the invitation before
        # it can deadlock against revocation, removal, archive or deletion.
        if not Room.objects.select_for_update().filter(pk=invite.room_id).exists():
            invite = None
        else:
            invite = qs.select_for_update().filter(pk=invite.pk).first()
    unavailable = "만료됐거나 중단된 초대예요. 방장에게 새 링크를 받아 주세요."
    if invite is None or invite.revoked or invite.expires_at <= timezone.now() or invite.room.archived_at:
        raise ValidationError(unavailable)
    if not allow_exhausted and invite.uses >= invite.max_uses:
        # Reopening an accepted invitation does not require another seat.
        if preview_for is None or not my_memberships(preview_for).filter(room_id=invite.room_id).exists():
            raise ValidationError(unavailable)
    return invite


def prepare_guest_join(request):
    # Rotate the anonymous session before issuing the first confirmation form.
    # This reservation grants no access. Tabs share it, and the browser already
    # has the new session cookie if the confirmation response never arrives.
    if not request.user.is_authenticated and not guest_identity(request) and "pending_guest_key" not in request.session:
        request.session.cycle_key()
        request.session["pending_guest_key"] = str(uuid.uuid4())


@transaction.atomic
def join_room(request, token, name):
    user = lock_user(request.user) if request.user.is_authenticated else None
    invite = get_invitation(token, lock=True, allow_exhausted=True)
    if user is not None:
        identity = {"user": user}
    else:
        previous = guest_identity(request)
        pending = request.session.get("pending_guest_key")
        key = previous or (uuid.UUID(pending) if pending else uuid.uuid4())
        identity = {"guest_key": key, "user": None}
    member = Membership.objects.filter(room=invite.room, **identity).first()
    if not (member and member.active) and not invite.usable:
        raise ValidationError("사용할 수 없는 초대예요. 새 링크를 받아 주세요.")
    if user is None and previous is None:
        if not pending:
            # Clients that confirm directly have not rotated at preview.
            request.session.cycle_key()
        request.session.pop("pending_guest_key", None)
        request.session["guest_identity"] = str(key)
    if member and member.active:
        return member
    if member:
        member.active, member.role, member.display_name = True, "guest", name.strip()[:40]
        member.save(update_fields=["active", "role", "display_name"])
    else:
        member = Membership.objects.create(room=invite.room, display_name=name.strip()[:40], role="guest", **identity)
    invite.uses += 1
    if invite.uses >= invite.max_uses and invite.issuance_slot:
        invite.issuance_slot = False
        invite.save(update_fields=["uses", "issuance_slot"])
    else:
        invite.save(update_fields=["uses"])
    bump(invite.room, member, "member.joined")
    return member


@transaction.atomic
def revoke_invitation(member, invite_id):
    member = fresh_member(member)
    require_owner(member)
    invite = get_object_or_404(Invitation, pk=invite_id, room=member.room)
    if invite.revoked:
        return
    invite.revoked = True
    invite.issuance_slot = False
    invite.save(update_fields=["revoked", "issuance_slot"])
    bump(member.room, member, "invite.revoked", {"invite_id": str(invite.pk)})


@transaction.atomic
def change_member(member, target_id, action, revoke_links=False):
    member = fresh_member(member)
    require_owner(member)
    target = Membership.objects.filter(pk=target_id, room=member.room, active=True).first()
    if target is None:
        raise Conflict("구성원의 참여 상태가 바뀌었어요. 최신 구성원 목록을 확인해 주세요.")
    if target.role == "owner":
        raise ValidationError("방장의 권한은 이 메뉴에서 바꿀 수 없어요.")
    if action == "promote":
        if target.user_id is None:
            raise ValidationError("구글 계정을 연결한 구성원만 관리자로 지정할 수 있어요.")
        if target.role == "admin":
            return
        target.role = "admin"
    elif action == "demote":
        if target.role == "guest":
            return
        target.role = "guest"
    elif action == "remove":
        target.active = False
        target.role = "guest"
        if revoke_links:
            member.room.invitations.filter(revoked=False).update(revoked=True, issuance_slot=False)
    else:
        raise ValidationError("이 작업은 할 수 없어요. 메뉴에서 다시 선택해 주세요.")
    target.save(update_fields=["role", "active"])
    if action in ("demote", "remove"):
        from care.services.automation import pause_member_rules
        pause_member_rules(target)
    bump(member.room, member, "member." + action, {"member_id": str(target.pk), "links_revoked": bool(revoke_links)})


@transaction.atomic
def update_personal(member, name, notices_enabled):
    member = fresh_member(member)
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 40 or type(notices_enabled) is not bool:
        raise ValidationError("표시 이름과 안내 표시 여부를 확인해 주세요.")
    name = name.strip()
    if member.display_name != name or member.notices_enabled != notices_enabled:
        member.display_name, member.notices_enabled = name, notices_enabled
        member.save(update_fields=["display_name", "notices_enabled"])
        bump(member.room, member, "member.preferences.updated")
    return member


@transaction.atomic
def leave_room(member):
    if settings.PUBLIC_DEMO:
        raise PermissionDenied()
    member = fresh_member(member)
    if member.role == "owner":
        raise ValidationError("방장은 공간을 나가기 전에 다른 계정 구성원에게 방장을 이전해 주세요.")
    member.active = False
    member.role = "guest"
    member.save(update_fields=["active", "role"])
    from care.services.automation import pause_member_rules
    pause_member_rules(member)
    bump(member.room, member, "member.left")


@transaction.atomic
def merge_guest_memberships(guest_key, user):
    if not guest_key:
        return
    user = lock_user(user)
    guests = Membership.objects.filter(guest_key=guest_key, user__isnull=True)
    room_ids = list(guests.values_list("room_id", flat=True))
    # Stable room order also serializes two account links into the same space.
    # Do not lock a membership first and later wait for the room in bump().
    rooms = list(Room.objects.select_for_update().filter(pk__in=room_ids).order_by("pk"))
    for guest in guests.filter(room__in=rooms).order_by("room_id", "pk").select_for_update():
        existing = Membership.objects.filter(room=guest.room, user=user).first()
        if existing is None:
            guest.user, guest.guest_key, guest.role = user, None, "guest"
            guest.save(update_fields=["user", "guest_key", "role"])
            bump(guest.room, guest, "member.account_linked")
            continue
        Activity.objects.filter(author=guest).update(author=existing)
        Activity.objects.filter(performer=guest).update(performer=existing)
        ActivityRevision.objects.filter(actor=guest).update(actor=existing)
        ActionReceipt.objects.filter(actor=guest).update(actor=existing)
        # Calendars and personal notices use dated snapshots, not the live row.
        # Never reactivate an assignment left behind by a removed participant.
        if guest.active and existing.active:
            day = local_date(guest.room)
            for routine in Routine.objects.filter(room=guest.room, assignee=guest):
                routine.assignee = existing
                routine.version += 1
                routine.save(update_fields=["assignee", "version"])
                RoutineVersion.objects.create(routine=routine, effective_on=day, snapshot=routine_snapshot(routine))
        Invitation.objects.filter(created_by=guest).update(created_by=existing)
        AuditEvent.objects.filter(actor=guest).update(actor=existing)
        # Keep the historical membership for protected relations and consume the old guest identity.
        dismissals = guest.notice_dismissals.values_list("notice_key", "stage")
        NoticeDismissal.objects.bulk_create(
            [NoticeDismissal(member=existing, notice_key=key, stage=stage) for key, stage in dismissals],
            ignore_conflicts=True,
        )
        guest.active, guest.guest_key = False, uuid.uuid4()
        guest.save(update_fields=["active", "guest_key"])
        bump(existing.room, existing, "member.account_linked")
