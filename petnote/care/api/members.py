"""Room membership, personal display settings and owner-only invitations."""
from django import forms
from django.conf import settings
from django.shortcuts import get_object_or_404
from django.urls import path, reverse

from care import services
from care.forms import InvitationForm
from care.models import Membership
from care.services.memberships import (
    INVITATION_REPLACE_BODY,
    INVITATION_REPLACE_CANCEL,
    INVITATION_REPLACE_CONFIRM,
    INVITATION_REPLACE_TITLE,
    InvitationReplacementRequired,
    active_invitations,
    update_personal,
)
from care.trial.lifecycle import is_trial
from .common import ApiProblem, form_data, form_schema, invalid_form, ok, room_endpoint
from .management import token_field


def person(row, viewer, *, manage_roles=False):
    return {"id": row.pk, "name": row.display_name, "role": row.role, "role_label": row.role_label,
            "is_self": row.pk == viewer.pk,
            "can_promote": manage_roles and row.role == "guest" and row.user_id is not None}


@room_endpoint("GET")
def people(request, member):
    rows = member.room.members.filter(active=True).order_by("joined_at", "pk")
    manage_roles = member.role == "owner" and not is_trial(request.user)
    return ok({"members": [person(row, member, manage_roles=manage_roles) for row in rows],
               "can_manage_roles": manage_roles})


@room_endpoint("GET", "POST")
def my_profile(request, member):
    if request.method == "POST":
        name = forms.CharField(min_length=1, max_length=40).clean(request.api_data.get("name"))
        enabled = request.api_data.get("notices_enabled")
        if type(enabled) is not bool or not isinstance(request.api_data.get("name"), str):
            raise ApiProblem(422, "validation_error", "표시 이름과 안내 표시 여부를 확인해 주세요.")
        member = update_personal(member, name, enabled)
    return ok({**person(member, member), "notices_enabled": member.notices_enabled})


@room_endpoint("POST")
def change(request, member, member_id):
    services.require_owner(member)
    action = request.api_data.get("action")
    revoke = request.api_data.get("revoke_links", False)
    if action not in ("promote", "demote", "remove") or type(revoke) is not bool:
        raise ApiProblem(422, "validation_error", "권한 변경 방식과 초대 중단 여부를 확인해 주세요.")
    get_object_or_404(Membership, pk=member_id, room_id=member.room_id)
    services.change_member(member, member_id, action, revoke_links=revoke)
    return ok({"id": member_id, "action": action})


def invitation_data(invite):
    return {"id": invite.pk, "created_at": invite.created_at, "expires_at": invite.expires_at,
            "max_uses": invite.max_uses, "uses": invite.uses, "revoked": invite.revoked, "usable": invite.usable}


@room_endpoint("GET", "POST")
def invitations(request, member):
    services.require_owner(member)
    form = token_field(InvitationForm(form_data(request.api_data, fields=InvitationForm.base_fields) if request.method == "POST" else None))
    if request.method == "POST":
        if not form.is_valid():
            return invalid_form(form)
        if not services.rate_limit(request, "invite-create", 20, 3600):
            raise ApiProblem(429, "rate_limited", "잠시 후 다시 초대해 주세요.")
        values = form.cleaned_data
        try:
            invite, token = services.create_invitation(
                member, values["hours"], values["max_uses"],
                request_token=values["request_token"], replace_key=values["replace_key"],
            )
        except InvitationReplacementRequired as pending:
            raise ApiProblem(409, "invitation_replacement_required", INVITATION_REPLACE_TITLE, {
                "replace_key": pending.replace_key, "body": INVITATION_REPLACE_BODY,
                "cancel": INVITATION_REPLACE_CANCEL, "confirm": INVITATION_REPLACE_CONFIRM,
            }) from None
        return ok({**invitation_data(invite), "replayed": token is None,
                   "invite_url": settings.APP_ORIGIN + reverse("join") + "#" + token if token else None},
                  status=201 if token else 200)
    rows = active_invitations(member.room).order_by("-created_at", "-pk")[:20]
    return ok({"invitations": [invitation_data(row) for row in rows], "limit": 20, "form": form_schema(form)})


@room_endpoint("POST")
def revoke(request, member, invite_id):
    services.revoke_invitation(member, invite_id)
    return ok({"id": invite_id, "revoked": True})


prefix = "rooms/<uuid:room_id>/"
urlpatterns = [
    path(prefix + "members/", people, name="members"),
    path(prefix + "members/me/", my_profile, name="my-membership"),
    path(prefix + "members/<uuid:member_id>/role/", change, name="member-role"),
    path(prefix + "invitations/", invitations, name="invitations"),
    path(prefix + "invitations/<uuid:invite_id>/revoke/", revoke, name="invitation-revoke"),
]
