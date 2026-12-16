"""Discovery, CSRF bootstrap, registered pets and invitation redemption."""
import re

from django.conf import settings
from django.contrib.auth import logout
from django.core.exceptions import PermissionDenied, ValidationError
from django.middleware.csrf import get_token
from django.urls import get_resolver, path, reverse

from care import services
from care.services.memberships import prepare_guest_join
from care.breeds import SPECIAL, picker_data
from care.forms import JoinForm
from care.models import SPECIES
from care.services.profiles import PetProfileForm, register_pet_with_result

from .common import ApiProblem, endpoint, form_data, form_schema, invalid_form, ok


def room_summary(room):
    return {"id": str(room.pk), "name": room.name, "species": room.species, "timezone": room.timezone,
            "version": room.settings_version, "revision": room.revision}


@endpoint("GET")
def index(request):
    routes = []
    resolver = get_resolver().namespace_dict["api_v1"][1]
    for entry in resolver.url_patterns:
        if not entry.name:
            continue
        pattern = str(entry.pattern)
        parameters = [{"name": name, "type": kind} for kind, name in re.findall(r"<(\w+):(\w+)>", pattern)]
        template = re.sub(r"<\w+:(\w+)>", r"{\1}", pattern)
        routes.append({"name": entry.name, "path": pattern, "template": template,
                       "parameters": parameters, "methods": list(entry.callback.api_methods)})
    return ok({"base": reverse("api_v1:index"), "session": reverse("api_v1:session"),
               "client_module": settings.STATIC_URL + "care/api-client.mjs", "routes": routes})


@endpoint("GET")
def session(request):
    user = request.user.is_authenticated
    guest = services.guest_identity(request) is not None
    login_url = reverse("google_start")
    return ok({"identity": "account" if user else "guest" if guest else "anonymous",
               "csrf_token": get_token(request), "login_url": login_url,
               "login_form": {"action": login_url, "method": "POST", "csrf_field": "csrfmiddlewaretoken",
                              "available": not user and settings.GOOGLE_CONFIGURED and not settings.DEMO_MODE},
               "can_register": user and not settings.PUBLIC_DEMO,
               "rooms_url": reverse("api_v1:rooms")})


@endpoint("POST")
def end_session(request):
    logout(request)
    return ok({"logged_out": True})


def _require_registration(request):
    if not request.user.is_authenticated:
        raise ApiProblem(401, "authentication_required", "반려동물을 등록하려면 로그인해 주세요.")
    if settings.PUBLIC_DEMO:
        raise PermissionDenied()


@endpoint("GET")
def new_room_schema(request):
    _require_registration(request)
    return ok({**form_schema(PetProfileForm()), "breeds_url": reverse("api_v1:breeds")})


@endpoint("GET", "POST")
def rooms(request):
    if request.method == "POST":
        _require_registration(request)
        form = PetProfileForm(form_data(request.api_data, fields=PetProfileForm.base_fields))
        form.fields["request_token"].required = True
        if not form.is_valid():
            return invalid_form(form)
        room, created = register_pet_with_result(request, form)
        if room is None:
            raise ApiProblem(429, "rate_limited", "등록 요청이 많아요. 잠시 후 다시 시도해 주세요.")
        room.refresh_from_db()
        return ok({**room_summary(room), "created": created, "replayed": not created}, status=201 if created else 200)
    return ok({"rooms": [{**room_summary(member.room), "membership_id": str(member.pk), "role": member.role}
                         for member in services.request_memberships(request)]})


@endpoint("GET")
def breeds(request):
    species = request.GET.get("species", "")
    if species and species not in dict(SPECIES):
        raise ApiProblem(422, "validation_error", "등록할 수 있는 동물 종류를 선택해 주세요.")
    if species and species not in ("dog", "cat"):
        return ok({"breeds": [], "other_choices": [], "accepts_subspecies": True})
    rows = picker_data()
    return ok({"breeds": [row for row in rows if not species or row["species"] == species],
               "accepts_subspecies": True, "other_choices": [{"value": key, "label": label} for key, label in SPECIAL]})


def _invitation_token(payload):
    value = payload.get("token")
    if not isinstance(value, str):
        return ""
    return value.strip().rsplit("#", 1)[-1]


@endpoint("POST")
def preview_invitation(request):
    if not services.rate_limit(request, "invite-preview", 30, 60):
        raise ApiProblem(429, "rate_limited", "요청이 많아요. 잠시 후 다시 시도해 주세요.")
    try:
        invite = services.get_invitation(_invitation_token(request.api_data), preview_for=request)
    except ValidationError:
        raise ApiProblem(410, "invitation_unavailable", "사용할 수 없는 초대예요.") from None
    prepare_guest_join(request)
    return ok({"room_name": invite.room.name, "expires_at": invite.expires_at})


@endpoint("POST")
def join(request):
    if not services.rate_limit(request, "invite-join", 12, 60):
        raise ApiProblem(429, "rate_limited", "참여 요청이 많아요. 잠시 후 다시 시도해 주세요.")
    values = {**request.api_data, "token": _invitation_token(request.api_data)}
    form = JoinForm(form_data(values, fields=JoinForm.base_fields))
    if not form.is_valid():
        return invalid_form(form)
    try:
        member = services.join_room(request, form.cleaned_data["token"], form.cleaned_data["display_name"])
    except services.Conflict:
        raise
    except ValidationError:
        raise ApiProblem(410, "invitation_unavailable", "사용할 수 없는 초대예요.") from None
    return ok({"room_id": str(member.room_id), "membership_id": str(member.pk), "role": member.role})


urlpatterns = [
    path("", index, name="index"), path("session/", session, name="session"),
    path("session/logout/", end_session, name="logout"),
    path("rooms/", rooms, name="rooms"), path("rooms/new/schema/", new_room_schema, name="room-create-schema"),
    path("breeds/", breeds, name="breeds"), path("join/preview/", preview_invitation, name="join-preview"),
    path("join/confirm/", join, name="join"),
]
