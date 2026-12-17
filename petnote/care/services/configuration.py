"""Module selection rules shared by the HTML and JSON interfaces."""
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404

from care import services
from care.models import Room
from care.modules import MODULES, SELECTABLE_MODULES
from care.services.organization import CATEGORY_SCOPES


def _read_configuration(room):
    # Version and rows must come from the same database snapshot.
    rows = list(Room.objects.filter(pk=room.pk).order_by("module_settings__position", "module_settings__id")
                .values_list("settings_version", "revision", "module_settings__key", "module_settings__enabled",
                             "module_settings__pinned"))
    if not rows:
        raise Http404()
    return rows[0][0], rows[0][1], {key: (enabled, pinned) for _, _, key, enabled, pinned in rows if key}


def config_state(room):
    version, revision, settings = _read_configuration(room)
    enabled = [key for key, (active, _) in settings.items() if active and key in SELECTABLE_MODULES]
    return {"version": version, "revision": revision, "order": enabled, "enabled": enabled,
            "pinned": [key for key in enabled if settings[key][1]]}


def save_module_config(member, values):
    if not isinstance(values, dict) or type(values.get("version")) is not int or values["version"] < 1:
        raise ValidationError("기능 설정이 바뀌었어요. 새로고침해 주세요.")
    enabled, pinned, order = (values.get(key) for key in ("enabled", "pinned", "order"))
    for keys in (enabled, pinned, order):
        if (not isinstance(keys, list) or len(keys) > len(MODULES)
                or any(not isinstance(key, str) or key not in MODULES for key in keys)
                or len(keys) != len(set(keys))):
            raise ValidationError("기능 목록과 순서를 확인해 주세요.")
    if set(order) != set(enabled) or not set(pinned) <= set(enabled):
        raise ValidationError("사용 중인 기능 안에서 순서와 오늘 표시를 정해 주세요.")
    services.update_modules(member, enabled, order + [key for key in MODULES if key not in enabled],
                            values["version"], pinned)


def category_state(room, category):
    title, keys = CATEGORY_SCOPES[category]
    keys = tuple(k for k in keys if k in SELECTABLE_MODULES)
    version, _, settings = _read_configuration(room)
    return {"ok": True, "category": category, "title": title, "version": version,
            "items": [{"key": k, "name": MODULES[k].name, "description": MODULES[k].description,
                       "selected": settings.get(k, (False, False))[0]} for k in keys]}


@transaction.atomic
def apply_category(member, category, values):
    member = services.fresh_member(member)
    services.require_manager(member)
    room = member.room
    if category not in CATEGORY_SCOPES:
        raise Http404()
    if not isinstance(values, dict) or type(values.get("version")) is not int or values["version"] < 1:
        raise ValidationError("선택 내용을 확인해 주세요.")
    selected = values.get("selected")
    keys = set(CATEGORY_SCOPES[category][1]) & set(SELECTABLE_MODULES)
    if not isinstance(selected, list) or any(not isinstance(k, str) or k not in keys for k in selected) or len(set(selected)) != len(selected):
        raise ValidationError("이 분류에 있는 기능만 선택할 수 있어요.")
    if room.settings_version != values["version"]:
        raise services.Conflict("다른 사람이 기능 설정을 바꿨어요. 최신 설정을 확인해 주세요.")
    rows = list(room.module_settings.all())
    before = {row.key for row in rows if row.enabled and row.key in keys}
    if before != set(selected):
        enabled = [row.key for row in rows if (row.key in selected if row.key in keys else row.enabled)]
        # Only activation changes. Order and every existing pin remain untouched.
        services.update_modules(member, enabled, [row.key for row in rows], room.settings_version, pinned=None)
    return category_state(room, category)
