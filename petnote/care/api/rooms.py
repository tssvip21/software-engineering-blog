"""Room state and the commands that change the profile, settings and modules."""
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.urls import path, reverse

from care import services
from care.modules import MODULES, SELECTABLE_MODULES
from care.services import configuration, organization
from care.services.profiles import PET_FIELDS, PetProfileForm, SpacePreferencesForm, save_pet, save_preferences

from .common import form_data, form_schema, invalid_form, ok, room_endpoint
from .session import room_summary


@room_endpoint("GET")
def room(request, member):
    links = {name: reverse("api_v1:" + name, args=[member.room_id]) for name in (
        "profile", "preferences", "modules", "groups", "members", "my-membership", "today", "room-state",
        "records", "timeline", "module-board", "statistics", "routines", "routine-schedule", "cadences", "supplies", "notices", "action")}
    return ok({**room_summary(member.room), "membership": {"id": str(member.pk), "name": member.display_name,
               "role": member.role, "can_manage": member.can_manage, "is_owner": member.role == "owner"}, "links": links})


@room_endpoint("GET")
def room_state(request, member):
    return ok({"revision": member.room.revision, "settings_version": member.room.settings_version,
               "groups_version": member.room.groups_version})


@room_endpoint("GET", "POST")
def profile(request, member):
    if request.method == "POST":
        services.require_manager(member)
        form = PetProfileForm(form_data(request.api_data), instance=member.room, member=member)
        if not form.is_valid():
            return invalid_form(form)
        return ok(save_pet(member, form))
    obj = member.room
    return ok({"id": str(obj.pk), "version": obj.settings_version,
               "values": {field: getattr(obj, field) for field in PET_FIELDS},
               "can_edit": member.can_manage, "schema_url": reverse("api_v1:profile-schema", args=[obj.pk])})


@room_endpoint("GET")
def profile_schema(request, member):
    return ok({**form_schema(PetProfileForm(instance=member.room, member=member)), "breeds_url": reverse("api_v1:breeds")})


@room_endpoint("GET", "POST")
def preferences(request, member):
    form = SpacePreferencesForm(form_data(request.api_data) if request.method == "POST" else None, member=member)
    if request.method == "POST":
        if not form.is_valid():
            return invalid_form(form)
        return ok(save_preferences(member, form))
    return ok(form_schema(form))


@room_endpoint("GET", "POST")
def modules(request, member):
    if request.method == "POST":
        services.require_manager(member)
        configuration.save_module_config(member, request.api_data)
        return ok(configuration.config_state(member.room))
    allowed = set(services.visible_modules(member))
    rows = []
    for setting in services.read_module_settings(member.room):
        if setting.key not in allowed or setting.key not in SELECTABLE_MODULES:
            continue
        spec = MODULES[setting.key]
        rows.append({"key": spec.key, "name": spec.name, "description": spec.description,
                     "category": organization.CATEGORY_OF[setting.key], "enabled": setting.enabled, "pinned": setting.pinned,
                     "statuses": spec.statuses})
    return ok({"version": member.room.settings_version, "modules": rows, "can_edit": member.can_manage,
               "categories": organization.categories_for(member, selectable_only=True)})


@room_endpoint("GET", "POST")
def module_category(request, member, category):
    services.require_manager(member)
    if category not in organization.CATEGORIES:
        raise Http404()
    result = (configuration.apply_category(member, category, request.api_data) if request.method == "POST"
              else configuration.category_state(member.room, category))
    return ok({key: value for key, value in result.items() if key != "ok"})


@room_endpoint("GET", "POST")
def groups(request, member):
    if request.method == "POST":
        services.require_manager(member)
        return ok(organization.save_groups(member, request.api_data))
    return ok({"version": member.room.groups_version, "can_edit": member.can_manage,
               "groups": [{"id": str(g.pk), "name": g.name, "keys": g.keys} for g in organization.groups_for(member)]})


@room_endpoint("POST")
def archive(request, member):
    services.archive_room(member, request.api_data.get("confirmation"))
    return ok({"archived": True})


@room_endpoint("POST")
def remove(request, member):
    services.delete_room(member, request.api_data.get("confirmation"))
    return ok({"deleted": True})


@room_endpoint("POST")
def leave(request, member):
    if settings.PUBLIC_DEMO:
        raise PermissionDenied()
    services.leave_room(member)
    return ok({"left": True})


prefix = "rooms/<uuid:room_id>/"
urlpatterns = [
    path(prefix, room, name="room"), path(prefix+"state/", room_state, name="room-state"),
    path(prefix+"profile/", profile, name="profile"), path(prefix+"profile/schema/", profile_schema, name="profile-schema"),
    path(prefix+"preferences/", preferences, name="preferences"), path(prefix+"modules/", modules, name="modules"),
    path(prefix+"modules/categories/<slug:category>/", module_category, name="module-category"),
    path(prefix+"groups/", groups, name="groups"), path(prefix+"archive/", archive, name="room-archive"),
    path(prefix+"delete/", remove, name="room-delete"), path(prefix+"leave/", leave, name="room-leave"),
]
