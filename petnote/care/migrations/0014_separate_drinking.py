"""Keep original activity IDs, times, revisions and quantities when splitting water."""
from django.db import migrations
from django.db.models import F, Max


def split_drinking(apps, schema_editor):
    db = schema_editor.connection.alias
    settings = apps.get_model("care", "ModuleSetting").objects.using(db)
    activities = apps.get_model("care", "Activity").objects.using(db)
    rooms = apps.get_model("care", "Room").objects.using(db)
    reminder = apps.get_model("care", "CareCadence").objects.using(db)
    groups = apps.get_model("care", "ModuleGroup").objects.using(db)
    last = dict(settings.values("room_id").annotate(pos=Max("position")).values_list("room_id", "pos"))
    water = {row.room_id: row for row in settings.filter(key="water")}
    existing = set(settings.filter(key="drink").values_list("room_id", flat=True))
    missing = set(rooms.values_list("pk", flat=True)) - existing
    settings.bulk_create([
        settings.model(room_id=room_id, key="drink", enabled=bool(water.get(room_id) and water[room_id].enabled),
                       pinned=bool(water.get(room_id) and water[room_id].pinned),
                       position=last.get(room_id, -1) + 1)
        for room_id in missing
    ], batch_size=200)
    activities.filter(module="water", payload__kind="measured").update(module="drink")
    reminder.filter(module="water", variant_field="kind", variant_value="measured").update(
        module="drink", variant_field="", variant_value="")
    for group in groups.iterator():
        if "water" in group.keys and "drink" not in group.keys:
            groups.filter(pk=group.pk).update(keys=group.keys + ["drink"])
    rooms.filter(pk__in=missing).update(settings_version=F("settings_version") + 1,
                                       groups_version=F("groups_version") + 1, revision=F("revision") + 1)


class Migration(migrations.Migration):
    dependencies = [("care", "0013_invitation_issuance_slot")]
    operations = [migrations.RunPython(split_drinking)]
