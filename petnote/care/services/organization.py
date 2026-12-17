"""Navigation categories and room-owned display groups, independent of analysis rules."""
import uuid

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import CharField, Value
from django.db.models.functions import Cast, Concat
from django.http import Http404

from care import services
from care.models import ModuleGroup, Room
from care.modules import MODULES

CATEGORIES = {
    "nutrition": ("급여·체중", ("meal", "treat", "water", "drink", "weight")),
    "activity": ("활동·휴식", ("walk", "play", "training", "sleep")),
    "wellbeing": ("상태·건강", ("toilet", "observation", "medication", "veterinary", "reproduction", "shedding")),
    "living": ("생활·환경", ("hygiene", "grooming", "cleaning", "environment", "inventory", "expense")),
}
CATEGORY_OF = {key: name for name, (_, keys) in CATEGORIES.items() for key in keys}


# Board and picker share a single grouping. History links keep their original scopes.
MODULE_CATEGORIES = {
    slug: (label, tuple(k for k, spec in MODULES.items() if spec.group == label))
    for slug, label in (
        ("weight", "체중 변화"), ("balance", "급여·활동"), ("condition", "몸 상태"),
        ("care", "병원·관리 이력"), ("resources", "물품·지출"),
    )
}
MODULE_CATEGORY_OF = {key: slug for slug, (_, keys) in MODULE_CATEGORIES.items() for key in keys}
CATEGORY_SCOPES = {**CATEGORIES, **MODULE_CATEGORIES}


def groups_for(member):
    allowed = set(services.visible_modules(member))
    # A private-only/mixed group's name may itself reveal a sensitive activity.
    return [group for group in member.room.module_groups.all() if set(group.keys) <= allowed]


def state(room, *, member=None):
    rows = list(Room.objects.filter(pk=room.pk).order_by("module_groups__position", "module_groups__id")
                .values_list("groups_version", "module_groups__pk", "module_groups__name", "module_groups__keys"))
    if not rows:
        raise Http404()
    allowed = set(services.visible_modules(member)) if member is not None else None
    return {"version": rows[0][0], "groups": [
        {"id": str(pk), "name": name, "keys": keys} for _, pk, name, keys in rows
        if pk is not None and (allowed is None or set(keys) <= allowed)]}


@transaction.atomic
def save_groups(member, data):
    member = services.fresh_member(member)
    services.require_manager(member)
    room = member.room  # fresh_member holds the room lock until this transaction commits.
    if not isinstance(data, dict) or type(data.get("version")) is not int:
        raise ValidationError("그룹 입력값을 확인해 주세요.")
    if room.groups_version != data["version"]:
        raise services.Conflict("다른 사람이 그룹을 바꿨어요. 최신 그룹을 확인해 주세요.")
    values = data.get("groups")
    if not isinstance(values, list) or len(values) > 20:
        raise ValidationError("그룹은 최대 20개까지 만들 수 있어요.")
    clean, names, ids = [], set(), set()
    owned = {group.pk: group for group in room.module_groups.all()}
    for row in values:
        if not isinstance(row, dict) or not isinstance(row.get("name"), str):
            raise ValidationError("그룹 이름을 확인해 주세요.")
        name = row["name"].strip()
        if not name or len(name) > 40 or name.casefold() in names:
            raise ValidationError("중복되지 않는 40자 이내의 그룹 이름을 입력해 주세요.")
        try:
            key = uuid.UUID(str(row["id"])) if row.get("id") else uuid.uuid4()
        except (ValueError, TypeError):
            raise ValidationError("그룹 정보를 확인하지 못했어요. 최신 그룹을 불러와 주세요.")
        if key in ids:
            raise ValidationError("다른 공간의 그룹이거나 같은 그룹이 두 번 들어 있어요.")
        keys = row.get("keys")
        if not isinstance(keys, list) or any(not isinstance(k,str) or k not in MODULES for k in keys) or len(keys)!=len(set(keys)):
            raise ValidationError("그룹에 넣을 기능을 확인해 주세요.")
        clean.append((key,name,keys)); names.add(name.casefold()); ids.add(key)
    new_ids = ids.difference(owned)
    if new_ids and ModuleGroup.objects.filter(pk__in=new_ids).exists():
        raise ValidationError("다른 공간의 그룹이에요.")
    removed = owned.keys() - ids
    if removed:
        room.module_groups.filter(pk__in=removed).delete()
    renamed = [owned[key] for key, name, _ in clean if key in owned and owned[key].name != name]
    # Keep the unique name constraint active, including during A↔B or longer cycles.
    if renamed:
        reserved = names | {row.name.casefold() for row in owned.values()}
        number = 0
        while any(name.startswith(f"~{number:x}:") for name in reserved):
            number += 1
        prefix = f"~{number:x}:"
        room.module_groups.filter(pk__in=[row.pk for row in renamed]).update(
            name=Concat(Value(prefix), Cast("pk", CharField()), output_field=CharField()))
    created, changed = [], []
    changed_fields = set()
    for position, (key, name, keys) in enumerate(clean):
        row = owned.get(key)
        if row is None:
            created.append(ModuleGroup(pk=key, room=room, name=name, keys=keys, position=position))
        elif (row.name, row.keys, row.position) != (name, keys, position):
            if row.name != name:
                changed_fields.add("name")
            if row.keys != keys:
                changed_fields.add("keys")
            if row.position != position:
                changed_fields.add("position")
            row.name, row.keys, row.position = name, keys, position
            changed.append(row)
    if changed:
        ModuleGroup.objects.bulk_update(changed, sorted(changed_fields))
    if created:
        try:
            with transaction.atomic():
                ModuleGroup.objects.bulk_create(created)
        except IntegrityError:
            if ModuleGroup.objects.filter(pk__in=new_ids).exists():
                raise services.Conflict("그룹이 이미 바뀌었어요. 새로고침한 뒤 다시 시도해 주세요.") from None
            raise
    if removed or created or changed:
        room.groups_version += 1
        room.save(update_fields=["groups_version"])
        services.bump(room, member, "groups.updated", {"count": len(clean)})
    return {"version": room.groups_version, "groups": [
        {"id": str(key), "name": name, "keys": keys} for key, name, keys in clean]}


def categories_for(member, *, selectable_only=False):
    from care.modules import SELECTABLE_MODULES
    allowed = set(services.visible_modules(member))
    if selectable_only:
        allowed.intersection_update(SELECTABLE_MODULES)
    return [{"key": category, "label": label, "keys": [key for key in keys if key in allowed]}
            for category, (label, keys) in MODULE_CATEGORIES.items()]


def browse_context(member):
    allowed=set(services.visible_modules(member))
    categories=categories_for(member)
    from care.modules import RETIRED_MODULES
    # Preserve stored keys and history scope; additionally show the replacement on the live board.
    groups=[{"key":"custom-"+str(g.pk),"label":g.name,"keys":list(dict.fromkeys(
        [x for x in g.keys if x in allowed]+[RETIRED_MODULES[x] for x in g.keys if x in RETIRED_MODULES and RETIRED_MODULES[x] in allowed]))} for g in groups_for(member)]
    return {"module_categories":categories,"custom_groups":groups,"module_browse_data":{"categories":categories,"groups":groups}}
