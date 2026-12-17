"""Membership, invitation and join request handlers."""

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import OperationalError
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from care import services
from care.services.memberships import (
    INVITATION_REPLACE_BODY,
    INVITATION_REPLACE_CANCEL,
    INVITATION_REPLACE_CONFIRM,
    INVITATION_REPLACE_TITLE,
    InvitationReplacementRequired,
    active_invitations,
    prepare_guest_join,
)
from care.forms import InvitationForm, JoinForm
from care.models import Membership
from care.views.common import error


def members_context(room, member, form=None, flash=None, confirmation=None):
    invites = list(active_invitations(room).order_by("-created_at", "-pk")) if member.role == "owner" else []
    invite_url = None
    if flash and flash.get("room_id") == str(room.pk) and any(str(x.pk) == flash.get("id") for x in invites):
        invite_url = flash["url"]
    return {"title": "구성원", "people": room.members.filter(active=True).order_by("joined_at"),
            "invitation_form": form or InvitationForm(), "invitations": invites, "invite_url": invite_url,
            "invite_confirmation": confirmation, "active_tab": "members"}


@require_GET
def members(request, room_id):
    room, member = services.get_room(request, room_id)
    flash = request.session.pop("created_invitation", None)
    return render(request, "care/space/members.html", members_context(room, member, flash=flash))


@require_POST
def invitation_create(request, room_id):
    room, member = services.get_room(request, room_id)
    services.require_owner(member)
    form = InvitationForm(request.POST)
    if form.is_valid():
        if not services.rate_limit(request, "invite-create", 20, 3600):
            return error(request, "잠시 후 다시 시도해 주세요", "초대 링크를 너무 자주 만들었어요. 잠시 후 다시 시도해 주세요.", 429)
        values = form.cleaned_data
        try:
            invite, token = services.create_invitation(
                member, values["hours"], values["max_uses"],
                request_token=values["request_token"], replace_key=values["replace_key"],
            )
        except InvitationReplacementRequired as pending:
            confirmation = {
                "title": INVITATION_REPLACE_TITLE, "body": INVITATION_REPLACE_BODY,
                "cancel": INVITATION_REPLACE_CANCEL, "confirm": INVITATION_REPLACE_CONFIRM,
                "values": {**values, "replace_key": pending.replace_key},
            }
            initial = {key: value for key, value in values.items() if key in ("hours", "max_uses")}
            return render(request, "care/space/members.html", members_context(
                room, member, form=InvitationForm(initial=initial), confirmation=confirmation), status=409)
        except services.Conflict as problem:
            form.add_error(None, problem)
            return render(request, "care/space/members.html", members_context(room, member, form=form), status=409)
        except OperationalError:
            return error(request, "잠시 후 다시 시도해 주세요", "초대 링크를 만들지 못했어요. 다시 시도해 주세요.", 503)
        if token:
            request.session["created_invitation"] = {
                "room_id": str(room.pk), "id": str(invite.pk), "url": settings.APP_ORIGIN + reverse("join") + "#" + token,
            }
        return redirect("members", room_id=room.pk)
    return render(request, "care/space/members.html", members_context(room, member, form=form), status=400)


@require_POST
def invitation_revoke(request, room_id, invite_id):
    room, member = services.get_room(request, room_id)
    services.require_owner(member)
    get_object_or_404(room.invitations, pk=invite_id)
    services.revoke_invitation(member, invite_id)
    messages.success(request, "초대 링크를 껐어요. 이미 들어온 사람은 구성원 메뉴에서 내보낼 수 있어요.")
    return redirect("members", room_id=room.pk)


@require_GET
def join_entry(request):
    # Share an unprivileged session before either tab submits a preview.
    # A late preview response must not replace an already confirmed session.
    prepare_guest_join(request)
    return render(request, "care/public/join_entry.html", {"title": "공간 참여", "autofocus_join": True})


@require_POST
def join_preview(request):
    if not services.rate_limit(request, "invite-preview", 30, 60):
        return error(request, "잠시 후 다시 시도해 주세요", "요청이 많아요. 잠시 후 다시 열어 주세요.", 429)
    token = request.POST.get("token", "").strip()
    if "#" in token:
        token = token.rsplit("#", 1)[-1]
    try:
        invite = services.get_invitation(token, preview_for=request)
    except ValidationError as exc:
        return error(request, "초대를 확인하지 못했어요", " ".join(exc.messages), 410)
    prepare_guest_join(request)
    form = JoinForm(initial={"token": token, "display_name": request.user.first_name[:40] if request.user.is_authenticated else ""})
    return render(request, "care/public/join.html", {"title": "공간 참여", "invited_room": invite.room, "form": form, "expires_at": invite.expires_at})


@require_POST
def join_confirm(request):
    if not services.rate_limit(request, "invite-join", 12, 60):
        return error(request, "잠시 후 다시 시도해 주세요", "요청이 많아요. 잠시 후 다시 시도해 주세요.", 429)
    form = JoinForm(request.POST)
    if form.is_valid():
        try:
            member = services.join_room(request, form.cleaned_data["token"], form.cleaned_data["display_name"])
        except ValidationError as exc:
            return error(request, "초대를 확인하지 못했어요", " ".join(exc.messages), 410)
        messages.success(request, "공간에 참여했어요.")
        return redirect("today", room_id=member.room_id)
    try:
        invite = services.get_invitation(request.POST.get("token", ""), preview_for=request)
    except ValidationError as exc:
        return error(request, "초대를 확인하지 못했어요", " ".join(exc.messages), 410)
    return render(request, "care/public/join.html", {"title": "공간 참여", "invited_room": invite.room, "form": form, "expires_at": invite.expires_at}, status=400)


@require_POST
def member_change(request, room_id, member_id):
    room, member = services.get_room(request, room_id)
    services.require_owner(member)
    get_object_or_404(Membership, pk=member_id, room=room, active=True)
    try:
        services.change_member(member, member_id, request.POST.get("action"), request.POST.get("revoke_links") == "1")
        if request.headers.get("X-Taily-UI") == "1":
            return JsonResponse({"ok": True, "message": "구성원 정보를 바꿨어요."})
        messages.success(request, "권한을 바꿨어요.")
    except ValidationError as exc:
        if request.headers.get("X-Taily-UI") == "1":
            return JsonResponse({"ok": False, "message": " ".join(exc.messages)},
                                status=409 if isinstance(exc, services.Conflict) else 400)
        messages.error(request, " ".join(exc.messages))
    return redirect("members", room_id=room.pk)


@require_POST
def room_leave(request, room_id):
    if settings.PUBLIC_DEMO:
        raise PermissionDenied("공개 시연에서는 나갈 수 없어요.")
    room, member = services.get_room(request, room_id)
    try:
        services.leave_room(member)
    except ValidationError as exc:
        return error(request, "지금은 이 공간에서 나갈 수 없어요", " ".join(exc.messages), 400)
    messages.success(request, "이 공간에서 나왔어요.")
    return redirect("home")
