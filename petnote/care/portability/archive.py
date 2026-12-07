"""Version-one room backups. Only application-owned care data enters this format."""
import hashlib
import json
import re
import time
import uuid
from dataclasses import dataclass
from datetime import date, time as wall_time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from django.utils import timezone

from django.conf import settings
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connections, models, transaction

from care import models as db
from care import services
from care.services.accounts import lock_user

from .access import lock_export_member
from .limits import file_limit

MAX_BYTES = file_limit()
MAX_ROWS = 50000
MAX_SECONDS = 45
FORMAT = "petnote-room"
VERSION = 1
ROOM_FIELDS = "name species subspecies breed_key size_origin maturity size birth_date sex timezone".split()
EMAIL = re.compile(r"(?<![\w.%+\-])[\w.%+\-]+@[\w.\-]+\.[^\W\d_]{2,}", re.UNICODE)
OMIT_KEYS = {"token", "client_key", "request_token", "fingerprint", "guest_key", "user_id", "email",
             "session", "oauth", "password", "secret", "bulk_revision", "access_token", "refresh_token",
             "api_key", "authorization", "cookie", "client_secret", "session_id", "private_key"}


@dataclass(frozen=True)
class Table:
    model: type
    scope: str
    fields: str
    links: tuple = ()

    @property
    def columns(self):
        return self.fields.split()


# Column names are deliberately explicit. New authentication or management fields
# cannot become part of a user's backup merely by being added to a Django model.
TABLES = {
    "modules": Table(db.ModuleSetting, "room", "key enabled pinned position"),
    "module_history": Table(db.ModuleConfigVersion, "room", "effective_at settings"),
    "groups": Table(db.ModuleGroup, "room", "name keys position"),
    "products": Table(db.Product, "room", "brand stock_item stock_unit name category notes package_label package_amount package_unit energy energy_basis grams_per_piece protein protein_kind fat fat_kind source active version updated_at"),
    "presets": Table(db.RecordPreset, "room", "module title data is_default active version created_at updated_at", (("product", "products"),)),
    "intervals": Table(db.CareCadence, "room", "module variant_field variant_value title interval unit first_due configured_at snoozed_until snoozed_at active version"),
    "routines": Table(db.Routine, "room", "end_date note name at weekdays start_date active version created_at"),
    "items": Table(db.RoutineItem, "routine__room", "module position active", (("routine", "routines"), ("preset", "presets"))),
    "routine_history": Table(db.RoutineVersion, "routine__room", "effective_on snapshot created_at", (("routine", "routines"),)),
    "rules": Table(db.AutomaticRecordRule, "room", "version created_at updated_at", (("item", "items"),)),
    "rule_versions": Table(db.AutomaticRuleVersion, "rule__room", "number effective_at snapshot created_at", (("rule", "rules"),)),
    "records": Table(db.Activity, "room", "module occurred_at ended_at status payload nutrition note voided void_reason version created_at updated_at", (("author", "actors"), ("performer", "actors"))),
    "edits": Table(db.ActivityRevision, "activity__room", "before after reason created_at", (("activity", "records"), ("actor", "actors"))),
    "runs": Table(db.RoutineRun, "item__routine__room", "date skipped_at skip_note", (("item", "items"), ("activity", "records"))),
    "occurrences": Table(db.AutomaticOccurrence, "rule__room", "day due_at state generated_activity_version individually_edited created_at updated_at", (("rule", "rules"), ("rule_version", "rule_versions"), ("activity", "records"))),
}


def encoded(obj):
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, cls=DjangoJSONEncoder,
                      sort_keys=True, separators=(",", ":")).encode()


def invalid():
    return ValidationError("지원하는 펫노트 백업 파일인지 확인해 주세요. 형식이나 내용이 달라졌어요.")


def budget(start):
    if time.monotonic() - start > MAX_SECONDS:
        raise ValidationError("처리 시간을 초과했어요. 다시 시도해 주세요.")


def alias(group, index):
    return f"{group}:{index + 1}"


class Export:
    def __init__(self, room):
        self.room = room
        self.ids = {}
        self.string_refs = {}
        self.actors = {}
        self.started = time.monotonic()
        self.size = 0

    def ref(self, group, key):
        if key is None:
            return None
        key = str(key)
        if group == "actors":
            if key not in self.ids["actors"]:
                raise invalid()
            return self.actors.setdefault(key, alias(group, len(self.actors)))
        if key not in self.ids[group]:
            raise invalid()
        return self.ids[group][key]

    def clean(self, value, field=""):
        if isinstance(value, dict):
            return {k: self.clean(v, k) for k, v in value.items()
                    if isinstance(k, str) and k.casefold() not in OMIT_KEYS and k != "$ref"}
        if isinstance(value, list):
            return [self.clean(v) for v in value]
        if isinstance(value, str):
            if field == "assignee_id":
                return None
            if field == "rule_version_id" and value in self.ids["rule_versions"]:
                return {"$ref": self.ref("rule_versions", value)}
            reference = field.endswith("_id") or field in {"id", "product", "actor", "confirmed_by", "routine_item", "performer"}
            if reference and value in self.ids["actors"]:
                return {"$ref": self.ref("actors", value)}
            if reference and value in self.string_refs:
                return {"$ref": self.string_refs[value]}
            if reference and re.fullmatch(r"[a-fA-F0-9-]{36}", value):
                return None
            return EMAIL.sub("[메일]", value) if "@" in value else value
        if isinstance(value, (date, wall_time)):
            return value.isoformat()
        return value

    def document(self):
        self.ids["actors"] = set(map(str, self.room.members.values_list("pk", flat=True)[:MAX_ROWS + 1]))
        if len(self.ids["actors"]) > MAX_ROWS:
            raise ValidationError("구성원 수가 백업 한도를 초과했어요.")
        count = 0
        for name, t in TABLES.items():
            query = t.model.objects.filter(**{t.scope: self.room}).order_by("pk")
            keys = list(query.values_list("pk", flat=True)[:MAX_ROWS - count + 1])
            count += len(keys)
            if count > MAX_ROWS:
                raise ValidationError("백업 한도는 연결 이력을 포함해 50,000건이에요.")
            self.ids[name] = {str(pk): alias(name, i) for i, pk in enumerate(keys)}
            if isinstance(t.model._meta.pk, models.UUIDField):
                self.string_refs.update(self.ids[name])
            budget(self.started)
        tables = {}
        for name, t in TABLES.items():
            output = tables[name] = []
            if not self.ids[name]:
                continue
            fields = t.columns
            columns = [*fields, *(k + "_id" for k, _ in t.links)]
            query = t.model.objects.filter(**{t.scope: self.room}).order_by("pk").values(*columns)
            for row in query.iterator(chunk_size=128):
                data = {k: self.clean(row[k]) for k in fields}
                data.update((k, self.ref(group, row[k + "_id"])) for k, group in t.links)
                self.size += len(encoded(data)) + 1
                if self.size > MAX_BYTES:
                    raise ValidationError(f"백업 파일 한도는 {MAX_BYTES // 1048576} MiB예요.")
                budget(self.started)
                output.append(data)
        return {"format": FORMAT, "version": VERSION, "actors": len(self.actors),
                "room": {k: self.clean(getattr(self.room, k)) for k in ROOM_FIELDS}, "tables": tables}


def digest(content):
    return hashlib.sha256(encoded(content)).hexdigest()


@transaction.atomic
def download(member):
    member = lock_export_member(member)
    services.require_owner(member)
    data = Export(member.room).document()
    seal = signing.Signer(salt="care.room-backup.v1").sign(digest(data))
    result = encoded({"backup": data, "seal": seal})
    if len(result) > MAX_BYTES:
        raise ValidationError(f"백업 파일 한도는 {MAX_BYTES // 1048576} MiB예요.")
    return result


def no_duplicates(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise invalid()
    return result



def validate_content(data):
    started = time.monotonic()
    sizes = {name: len(rows) for name, rows in data["tables"].items()}
    sizes["actors"] = data["actors"]

    def check_ref(value, group=None):
        if not isinstance(value, str):
            raise invalid()
        parts = value.split(":")
        if (len(parts) != 2 or parts[0] not in sizes or (group and parts[0] != group)
                or not parts[1].isascii() or not parts[1].isdigit() or len(parts[1]) > 6
                or not 1 <= int(parts[1]) <= sizes[parts[0]]):
            raise invalid()

    def check_tree(value, depth=0):
        if depth > 20:
            raise invalid()
        if isinstance(value, dict):
            if "$ref" in value:
                if set(value) != {"$ref"}:
                    raise invalid()
                check_ref(value["$ref"])
            else:
                for child in value.values():
                    check_tree(child, depth + 1)
        elif isinstance(value, list):
            for child in value:
                check_tree(child, depth + 1)

    def check_value(field, value):
        if value is None:
            if not field.null:
                raise invalid()
            return
        if isinstance(field, models.JSONField):
            expected = list if field.name in ("weekdays", "keys") else dict
            if not isinstance(value, expected):
                raise invalid()
            check_tree(value)
            return
        if isinstance(field, models.BooleanField):
            if type(value) is not bool:
                raise invalid()
            return
        if isinstance(field, models.IntegerField):
            if type(value) is not int or value < 0:
                raise invalid()
            return
        if not isinstance(value, str):
            raise invalid()
        typed = field.to_python(value)
        if isinstance(field, models.DateTimeField) and timezone.is_naive(typed):
            raise invalid()
        if isinstance(field, models.CharField) and len(value) > field.max_length:
            raise invalid()
        if field.choices and value and value not in dict(field.flatchoices):
            raise invalid()

    for key, value in data["room"].items():
        check_value(db.Room._meta.get_field(key), value)
    for name, table in TABLES.items():
        fields = [(key, table.model._meta.get_field(key)) for key in table.columns]
        links = [(key, group, table.model._meta.get_field(key).null) for key, group in table.links]
        for row in data["tables"][name]:
            for key, field in fields:
                check_value(field, row[key])
            for key, group, nullable in links:
                if row[key] is not None or not nullable:
                    check_ref(row[key], group)
            budget(started)


def parse_upload(upload):
    if upload is None or not 0 < upload.size <= MAX_BYTES:
        raise ValidationError(f"{MAX_BYTES // 1048576} MiB 이하의 백업 JSON 파일을 선택해 주세요.")
    raw = upload.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise invalid()
    try:
        envelope = json.loads(raw.decode("utf-8"), object_pairs_hook=no_duplicates)
        if not isinstance(envelope, dict) or set(envelope) != {"backup", "seal"}:
            raise invalid()
        data = envelope["backup"]
        checksum = digest(data)
        if signing.Signer(salt="care.room-backup.v1").unsign(envelope["seal"]) != checksum:
            raise invalid()
        if (not isinstance(data, dict) or set(data) != {"format", "version", "actors", "room", "tables"}
                or data["format"] != FORMAT or type(data["version"]) is not int or data["version"] != VERSION
                or type(data["actors"]) is not int or not 0 <= data["actors"] <= MAX_ROWS
                or set(data["room"]) != set(ROOM_FIELDS) or set(data["tables"]) != set(TABLES)):
            raise invalid()
        ZoneInfo(data["room"]["timezone"])
        total = 0
        for name, t in TABLES.items():
            rows = data["tables"][name]
            fields = set(t.columns) | {key for key, _ in t.links}
            if not isinstance(rows, list) or any(not isinstance(row, dict) or set(row) != fields for row in rows):
                raise invalid()
            total += len(rows)
        if total > MAX_ROWS:
            raise invalid()
        validate_content(data)
    except (ValueError, UnicodeError, TypeError, AttributeError, KeyError, RecursionError, signing.BadSignature, ZoneInfoNotFoundError):
        raise invalid() from None
    return data, checksum


def preview_proof(user, checksum):
    return signing.dumps([str(user.pk), checksum], salt="care.room-preview.v1")


def _restore_timestamps(model, objects, fields, rows, using):
    """Bulk inserts set automatic timestamps to now. Restore the original values in this transaction."""
    connection = connections[using]
    quote = connection.ops.quote_name
    assignments = ", ".join(f"{quote(field.column)} = %s" for field in fields)
    pk = model._meta.pk
    sql = f"UPDATE {quote(model._meta.db_table)} SET {assignments} WHERE {quote(pk.column)} = %s"
    parameters = [
        [*(field.get_db_prep_save(field.to_python(row[field.name]), connection) for field in fields),
         pk.get_db_prep_save(obj.pk, connection)]
        for obj, row in zip(objects, rows, strict=True)
    ]
    with connection.cursor() as cursor:
        cursor.executemany(sql, parameters)


class Import:
    def __init__(self, data, room, owner):
        self.room, self.owner = room, owner
        self.data = data
        self.ids = {}
        self.rules = {}
        self.latest_versions = {}
        self.started = time.monotonic()

    def resolve(self, value):
        if isinstance(value, dict):
            if set(value) == {"$ref"}:
                return str(self.lookup(value["$ref"]))
            return {k: self.resolve(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.resolve(v) for v in value]
        return value

    def lookup(self, ref):
        if ref not in self.ids or self.ids[ref] is None:
            raise invalid()
        return self.ids[ref]

    def apply(self):
        for name, spec in TABLES.items():
            is_uuid = isinstance(spec.model._meta.pk, models.UUIDField)
            for i in range(len(self.data["tables"][name])):
                self.ids[alias(name, i)] = uuid.uuid4() if is_uuid else None
        actors = []
        for i in range(self.data["actors"]):
            key = alias("actors", i)
            obj = db.Membership(room=self.room, guest_key=uuid.uuid4(), active=False,
                                role="guest", display_name=f"이전 보호자 {i + 1}")
            self.ids[key] = obj.pk
            actors.append(obj)
        db.Membership.objects.bulk_create(actors, batch_size=100)
        for name, spec in TABLES.items():
            rows = self.data["tables"][name]
            columns = spec.columns
            fields = [spec.model._meta.get_field(key) for key in columns]
            times = [field for field in fields if getattr(field, "auto_now", False) or getattr(field, "auto_now_add", False)]
            for start in range(0, len(rows), 128):
                objs = []
                for i, row in enumerate(rows[start:start + 128], start):
                    attrs = {k: self.resolve(row[k]) for k in columns}
                    for key, target in spec.links:
                        ref = row[key]
                        if ref is not None and (not isinstance(ref, str) or not ref.startswith(target + ":")):
                            raise invalid()
                        attrs[key + "_id"] = self.lookup(ref) if ref is not None else None
                    if spec.scope == "room":
                        attrs["room"] = self.room
                    if name == "rule_versions":
                        # History explains existing occurrences. Only a new local opt-in may generate one.
                        attrs["snapshot"] = {**attrs["snapshot"], "restored_history": True}
                    if name == "rules":
                        attrs.update(enabled=False, configured_by=self.owner, cursor_on=services.local_date(self.room))
                    obj = spec.model(pk=self.ids[alias(name, i)], **attrs)
                    objs.append(obj)
                spec.model.objects.bulk_create(objs, batch_size=100)
                for i, obj in enumerate(objs, start):
                    self.ids[alias(name, i)] = obj.pk
                    if name == "rules":
                        self.rules[obj.pk] = obj
                    if name == "rule_versions":
                        previous = self.latest_versions.get(obj.rule_id)
                        if previous is None or previous.number < obj.number:
                            self.latest_versions[obj.rule_id] = obj
                if times:
                    _restore_timestamps(spec.model, objs, times, rows[start:start + len(objs)], self.room._state.db)
                budget(self.started)
        # Record the receiving space's off state even if the newest source version
        # was on. A later opt-in creates a fresh version at the user's local instant.
        paused = []
        now = timezone.now()
        for rule in self.rules.values():
            previous = self.latest_versions.get(rule.pk)
            rule.version = max(rule.version, previous.number if previous else 0) + 1
            snap = {**(previous.snapshot if previous else {}), "enabled": False}
            paused.append(db.AutomaticRuleVersion(rule=rule, number=rule.version, effective_at=now, snapshot=snap))
        if paused:
            db.AutomaticRuleVersion.objects.bulk_create(paused, batch_size=100)
            db.AutomaticRecordRule.objects.bulk_update(self.rules.values(), ["version"], batch_size=100)


@transaction.atomic
def restore(user, data, checksum, proof):
    if settings.PUBLIC_DEMO or not user.is_authenticated:
        raise PermissionDenied
    try:
        verified = signing.loads(proof, salt="care.room-preview.v1", max_age=900)
    except (signing.BadSignature, TypeError):
        raise ValidationError("미리보기 시간이 지났어요. 파일을 다시 확인해 주세요.") from None
    if verified != [str(user.pk), checksum]:
        raise ValidationError("미리 본 파일과 달라요. 다시 확인해 주세요.")
    # Account lifecycle and concurrent copies serialize on the recipient. A retry
    # identifies the same copy without storing a source room ID or a file on disk.
    user = lock_user(user)
    room_id = uuid.uuid5(uuid.NAMESPACE_URL, f"petnote.room-backup.v1/{user.pk}/{checksum}")
    existing = db.Room.objects.filter(pk=room_id).first()
    if existing:
        if existing.owner_id != user.pk or existing.archived_at:
            raise ValidationError("이미 복원했던 공간이에요. 공간 관리에서 확인해 주세요.")
        return existing, False
    room = db.Room.objects.create(id=room_id, owner=user, **{**data["room"], "name": data["room"]["name"][:34] + " (복원)"})
    owner = db.Membership.objects.create(room=room, user=user, display_name="보호자", role="owner")
    Import(data, room, owner).apply()
    services.bump(room, owner, "room.restored_from_backup")
    return room, True
