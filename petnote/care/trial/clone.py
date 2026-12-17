"""Copy the trial template into a new owner's rooms with a few bulk statements.

Every identifier is replaced, dates move relative to the visit, and
records that would lie in the future at this moment are left out, so the routines
due later today stay open.
"""
import gzip
import json
import re
import uuid
from datetime import date, datetime, timedelta
from functools import lru_cache

from django.db import DEFAULT_DB_ALIAS, connections, models, transaction
from django.db.models import OuterRef, Subquery
from django.utils import timezone

from care.models import Activity, ActivityRevision, Membership, Room, RoutineRun
from care.services.records import activity_snapshot
from care.trial.template import FIXTURE, FORMAT, MODELS, TZ

UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
MOMENT = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?")
# Values describing the animal, not the care history, keep their template dates.
FIXED_DATES = {("room", "birth_date")}
BATCH = 500
_NEW_OWNER = object()
# A creation revision per copied record doubles the size of a trial (about 1.3 MB of 2.7 MB with
# indexes). History still records every change made during the trial; cancelled records recover
# from their cancellation revision. Set True to copy creation entries as well.
COPY_CREATION_REVISIONS = False


@lru_cache(maxsize=1)
def fixture():
    with gzip.open(FIXTURE, "rb") as source:
        data = json.loads(source.read().decode())
    if data.get("format") != FORMAT:
        raise RuntimeError("Trial template format does not match this code. Rebuild it with build_trial_template.")
    by_label = {table["model"]: table["rows"] for table in data["tables"]}
    if set(by_label) != {model._meta.label_lower for model in MODELS}:
        raise RuntimeError("Trial template tables do not match this code. Rebuild it with build_trial_template.")
    known = set()
    for model in MODELS:
        fields = {field.attname for field in model._meta.concrete_fields}
        rows = by_label[model._meta.label_lower]
        if any(set(row) != fields for row in rows):
            raise RuntimeError("Trial template columns do not match the models. Rebuild it with build_trial_template.")
        known.update(row[field.attname] for row in rows for field in _copied_ids(model) if row[field.attname])
    # Every identifier in the template must be one that the copy replaces.
    if set(UUID.findall(json.dumps(data["tables"]))) - known:
        raise RuntimeError("Trial template refers to rows it does not contain.")
    if any(row["weekdays"] != list(range(7)) for row in by_label["care.routine"]):
        raise RuntimeError("Trial routines must repeat daily so that moving dates keeps their schedule.")
    return data["base_day"], data["owner_user"], by_label


@lru_cache(maxsize=None)
def _copied_ids(model):
    return [field for field in model._meta.concrete_fields if isinstance(field, models.UUIDField)
            and (field.primary_key or field.name in ("guest_key", "client_key"))]


class _Copier:
    def __init__(self, shift, ids):
        self.shift, self.ids = shift, ids

    def text(self, value):
        if len(value) < 10:
            return value
        if len(value) >= 36:
            value = UUID.sub(lambda match: self.ids.get(match.group(0), match.group(0)), value)
        if DAY.fullmatch(value):
            return (date.fromisoformat(value) + self.shift).isoformat()
        if MOMENT.fullmatch(value):
            parsed = datetime.fromisoformat(value)
            moved = (parsed + self.shift).isoformat()
            return moved.replace("+00:00", "Z") if value.endswith("Z") else moved
        return value

    def json(self, value):
        if isinstance(value, dict):
            return {key: self.json(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self.json(item) for item in value]
        return self.text(value) if isinstance(value, str) else value

    def field(self, model, field, value):
        if value is None:
            return None
        if isinstance(field, models.JSONField):
            return self.json(value)
        if isinstance(value, str) and len(value) >= 36:
            value = self.ids.get(value) or UUID.sub(lambda match: self.ids.get(match.group(0), match.group(0)), value)
        value = field.to_python(value)
        if (model._meta.model_name, field.name) in FIXED_DATES:
            return value
        if isinstance(field, (models.DateTimeField, models.DateField)):
            return value + self.shift
        return value


@lru_cache(maxsize=None)
def _auto_stamped(model):
    return [field for field in model._meta.concrete_fields
            if isinstance(field, models.DateField) and (field.auto_now or field.auto_now_add)]


def _prepare_activity_inserts(rows):
    """Adapt the copied timestamps and bind values before acquiring the writer."""
    if not rows:
        return ()
    fields = Activity._meta.concrete_fields
    db = connections[DEFAULT_DB_ALIAS]
    quote = db.ops.quote_name
    table = quote(Activity._meta.db_table)
    columns = ", ".join(quote(field.column) for field in fields)
    group = "(" + ", ".join(["%s"] * len(fields)) + ")"
    statement = f"INSERT INTO {table} ({columns}) VALUES "
    adapters = [(field.attname, field.get_db_prep_save) for field in fields]
    batch = min(BATCH, db.ops.bulk_batch_size(fields, rows))
    statements = []
    for i in range(0, len(rows), batch):
        block = rows[i:i + batch]
        values = [adapt(row[name], db) for row in block for name, adapt in adapters]
        statements.append((statement + ", ".join([group] * len(block)), values))
    return statements


def _insert_activities(statements):
    """Write batched rows without replacing their copied timestamps."""
    if not statements:
        return
    with connections[DEFAULT_DB_ALIAS].cursor() as cursor:
        for sql, values in statements:
            cursor.execute(sql, values)


@lru_cache(maxsize=None)
def _copy_fields(model):
    return tuple(field for field in model._meta.concrete_fields
                 if not (field.primary_key and not isinstance(field, models.UUIDField))
                 and not (model is Activity and field.name in ("created_at", "updated_at", "client_key")))


def prepare_copy(owner_name, now=None):
    """Shift and validate a fresh copy of the static template without doing any database work."""
    base_day, template_owner, tables = fixture()
    now = now or timezone.now()
    local_now = timezone.localtime(now, TZ)
    # Keep the presentation day empty, including overnight sessions and linked routines.
    presentation = local_now.date() == date(2026, 12, 18)
    anchor = local_now.date() - timedelta(days=int(presentation))
    shift = anchor - date.fromisoformat(base_day)
    as_of = local_now.replace(hour=0, minute=0, second=0, microsecond=0) if presentation else now
    cutoff = as_of - timedelta(minutes=3)
    ids = {}
    for model in MODELS:
        for row in tables[model._meta.label_lower]:
            for field in _copied_ids(model):
                if row[field.attname]:
                    ids[row[field.attname]] = str(uuid.uuid4())
    copier = _Copier(shift, ids)
    prepared, skipped = [], set()
    activity_statements = ()
    for model in MODELS:
        objects = []
        copy_fields = _copy_fields(model)
        for row in tables[model._meta.label_lower]:
            values = {}
            for field in copy_fields:
                value = row[field.attname]
                if field.attname in ("owner_id", "user_id") and value == template_owner:
                    values[field.attname] = _NEW_OWNER
                else:
                    values[field.attname] = copier.field(model, field, value)
            if model is Membership:
                if values["user_id"] is _NEW_OWNER:
                    values["display_name"] = owner_name[:40]
                elif values["user_id"] is None:
                    values["guest_key"] = uuid.uuid4()
            if model is Activity:
                values["client_key"] = uuid.uuid4()
                late = values["ended_at"] or values["occurred_at"]
                finish = late
                # Some completed sessions only store duration, with no ended_at.
                if presentation and not values["ended_at"] and values["module"] in ("walk", "play", "training", "sleep"):
                    finish += timedelta(minutes=float(values["payload"].get("minutes") or 0))
                if finish > cutoff and (presentation or values["status"] != "planned"):
                    skipped.add(values["id"])
                    continue
                # Completed entries follow the activity; plans predate the visit.
                entered = cutoff - timedelta(days=1) if values["status"] == "planned" else late + timedelta(minutes=2)
                values["created_at"] = values["updated_at"] = entered
            if model is RoutineRun and values["activity_id"] in skipped:
                continue
            objects.append(values)
        if model is Activity:
            activity_statements = _prepare_activity_inserts(objects)
        prepared.append((model, objects))
    return prepared, activity_statements


@transaction.atomic
def insert_copy(user, prepared):
    """Persist one prepared template for the new owner in the caller's transaction."""
    created, stamps = {}, []
    tables, activity_statements = prepared
    for model, rows in tables:
        if model is Activity:
            _insert_activities(activity_statements)
            created[model] = rows
            continue
        objects = []
        fields = _auto_stamped(model)
        owner_fields = tuple(field.attname for field in _copy_fields(model)
                             if field.attname in ("owner_id", "user_id"))
        for row in rows:
            values = row.copy() if owner_fields else row
            for name in owner_fields:
                if values[name] is _NEW_OWNER:
                    values[name] = user.pk
            obj = model(**values)
            objects.append(obj)
            if fields:
                stamps.append((model, obj, {field.attname: values[field.attname] for field in fields}))
        model.objects.bulk_create(objects, batch_size=BATCH)
        created[model] = objects
    # bulk_create stamps auto_now fields with the current time; restore the copied history.
    for model in {model for model, _, _ in stamps}:
        rows = [(obj, values) for owner_model, obj, values in stamps if owner_model is model]
        for obj, values in rows:
            for name, value in values.items():
                setattr(obj, name, value)
        model.objects.bulk_update([obj for obj, _ in rows], list(rows[0][1]), batch_size=BATCH)
    if COPY_CREATION_REVISIONS:
        room_ids = [room.pk for room in created[Room]]
        activities = (Activity(**row) for row in created[Activity])
        ActivityRevision.objects.bulk_create(
            [ActivityRevision(activity=activity, actor_id=activity.author_id, before={}, after=activity_snapshot(activity), reason="기록 생성")
             for activity in activities], batch_size=BATCH)
        ActivityRevision.objects.filter(activity__room_id__in=room_ids).update(
            created_at=Subquery(Activity.objects.filter(pk=OuterRef("activity_id")).values("created_at")[:1]))
    return created[Room]


def copy_into(user, owner_name, now=None):
    """Create the template rooms for the provided owner."""
    return insert_copy(user, prepare_copy(owner_name, now=now))
