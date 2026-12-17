"""Completion-based, explicitly user-configured care intervals.

Display rules never grant permissions and never imply an unrecorded activity was missed.
"""
from collections import defaultdict
from datetime import timedelta
from zoneinfo import ZoneInfo

from dateutil.relativedelta import relativedelta
from django import forms
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from care import services
from care.forms import DateInput
from care.models import Activity, CareCadence
from care.modules import MODULES

VARIANT_FIELDS = {
    "water": "kind", "toilet": "kind", "hygiene": "task", "grooming": "task",
    "cleaning": "target", "veterinary": "kind", "sleep": "kind", "environment": "metric",
    "reproduction": "kind", "shedding": "kind", "expense": "category",
}
LIMITS = {"days": 366, "weeks": 52, "months": 24}


def activity_options(keys):
    options = {}
    for key in keys:
        spec = MODULES[key]
        field = VARIANT_FIELDS.get(key, "")
        variants = next((f.choices for f in spec.fields if f.key == field), ())
        if key == "sleep":
            options["sleep:kind:rest"] = (key, "kind", "rest", spec.name)
        elif variants:
            for value, label in variants:
                if key == "reproduction" and value in ("heat", "egg"):
                    continue
                options[f"{key}:{field}:{value}"] = (key, field, value, spec.name + " · " + label)
        else:
            options[key + "::"] = (key, "", "", spec.name)
    return options


class CadenceForm(forms.Form):
    activity = forms.ChoiceField(label="반복할 항목")
    title = forms.CharField(label="알림 이름 (선택)", max_length=80, required=False)
    interval = forms.IntegerField(label="반복 간격", min_value=1, max_value=366, widget=forms.NumberInput(attrs={"inputmode": "numeric", "placeholder": "직접 정해 주세요"}))
    unit = forms.ChoiceField(label="간격 단위", choices=[("days", "일"), ("weeks", "주"), ("months", "개월")])
    first_due = forms.DateField(label="다음 알림 날짜", widget=DateInput())
    active = forms.BooleanField(label="반복 알림 사용", required=False, initial=True)
    version = forms.IntegerField(widget=forms.HiddenInput, required=False, min_value=1)

    def __init__(self, *args, member, instance=None, **kwargs):
        self.member, self.instance = member, instance
        enabled = set(member.room.module_settings.filter(enabled=True).values_list("key", flat=True))
        if instance:
            enabled.add(instance.module)
        keys = [key for key in services.visible_modules(member) if key in enabled]
        from care.modules import RETIRED_MODULES
        keys = [key for key in keys if key not in RETIRED_MODULES or (instance and key == instance.module)]
        self.options = activity_options(keys)
        if instance and instance.module == "sleep" and "sleep:kind:rest" in self.options:
            self.options.pop("sleep:kind:rest")
            self.options[f"sleep:{instance.variant_field}:{instance.variant_value}"] = (
                "sleep", instance.variant_field, instance.variant_value, MODULES["sleep"].name)
        initial = kwargs.setdefault("initial", {})
        initial.setdefault("first_due", services.local_date(member.room))
        if instance:
            initial.update({"activity": f"{instance.module}:{instance.variant_field}:{instance.variant_value}",
                            "title": instance.title, "interval": instance.interval, "unit": instance.unit,
                            "first_due": state(instance, member.room)["next_due"], "active": instance.active,
                            "version": instance.version})
        super().__init__(*args, **kwargs)
        self.fields["activity"].choices = [("", "활동을 선택해 주세요")] + [(k, v[3]) for k, v in self.options.items()]
        self.fields["first_due"].help_text = "날짜나 간격을 바꾸면 여기서 정한 날짜부터 다시 알려드려요."
        self.fields["interval"].help_text = "원하는 간격을 정해 주세요. 완료한 날부터 다음 날짜를 잡아요."

    def clean(self):
        data = super().clean()
        if data.get("activity"):
            data["selection"] = self.options[data["activity"]]
            data["title"] = data.get("title") or data["selection"][3]
        if data.get("unit") and data.get("interval", 0) > LIMITS[data["unit"]]:
            self.add_error("interval", f"이 단위는 {LIMITS[data['unit']]}까지 입력할 수 있어요.")
        day = data.get("first_due")
        today = services.local_date(self.member.room)
        if day and not today - timedelta(days=366) <= day <= today + timedelta(days=3660):
            self.add_error("first_due", "지난 1년부터 앞으로 10년 안의 날짜를 선택해 주세요.")
        return data


def matches(cadence, activity):
    if activity.module != cadence.module or activity.voided or activity.status != "done":
        return False
    provenance = activity.payload.get("_provenance") if isinstance(activity.payload, dict) else None
    if not isinstance(activity.payload, dict) or isinstance(provenance, dict) and provenance.get("source") == "automatic":
        return False
    if cadence.module == "medication" and activity.payload.get("result") != "given":
        return False
    if cadence.module == "sleep":
        return True
    return not cadence.variant_field or str(activity.payload.get(cadence.variant_field, "")) == cadence.variant_value


def completion_evidence_time(activity):
    """When a caregiver actually recorded or confirmed a completed activity."""
    times = [activity.created_at, activity.ended_at or activity.occurred_at]
    provenance = activity.payload.get("_provenance")
    if isinstance(provenance, dict) and provenance.get("source") == "confirmed":
        raw = provenance.get("confirmed_at")
        try:
            at = parse_datetime(raw) if isinstance(raw, str) else None
        except ValueError:
            at = None
        if at is not None and timezone.is_aware(at):
            times.append(at)
    return max(times)


def possible_completions(since):
    return Q(created_at__gte=since) | Q(occurred_at__gte=since) | Q(ended_at__gte=since) | Q(
        updated_at__gte=since, payload___provenance__source="confirmed")


def state(cadence, room, *, today=None, records=None, enabled=None):
    now = timezone.now()
    tz = ZoneInfo(room.timezone)
    today = today or now.astimezone(tz).date()
    if records is None:
        records = Activity.objects.filter(room=room, module=cadence.module, voided=False, status="done").filter(
            possible_completions(cadence.configured_at)
        ).select_related("author")
    candidates = []
    for activity in records:
        # A setting change explicitly starts a new schedule; older entries are not reinterpreted.
        completed_at = activity.ended_at or activity.occurred_at
        if not matches(cadence, activity):
            continue
        if not cadence.configured_at <= completion_evidence_time(activity) <= now:
            continue
        day = completed_at.astimezone(tz).date()
        if cadence.configured_at.astimezone(tz).date() <= day <= today:
            candidates.append(activity)
    latest = max(candidates, key=lambda a: (a.ended_at or a.occurred_at, a.created_at, str(a.pk)), default=None)
    due = cadence.first_due
    if latest:
        day = (latest.ended_at or latest.occurred_at).astimezone(tz).date()
        due = day + relativedelta(**{cadence.unit: cadence.interval})
    snoozed = bool(cadence.snoozed_until and cadence.snoozed_at and (
        not latest or completion_evidence_time(latest) <= cadence.snoozed_at
    ))
    if snoozed:
        due = max(due, cadence.snoozed_until)
    if enabled is None:
        enabled = room.module_settings.filter(key=cadence.module, enabled=True).exists()
    paused = not cadence.active or not enabled
    return {"cadence": cadence, "spec": MODULES[cadence.module], "next_due": due,
            "last": latest, "due": not paused and due <= today, "paused": paused,
            "snoozed": snoozed, "overdue_days": max(0, (today-due).days),
            "interval_label": f"{cadence.interval}{cadence.get_unit_display()}",
            "tomorrow": today + timedelta(days=1)}


def schedule(member, *, include_paused=False):
    room = member.room
    enabled = {setting.key for setting in services.read_module_settings(room) if setting.enabled}
    visible = set(services.visible_modules(member))
    eligible = room.cadences.filter(module__in=visible)
    if not include_paused:
        eligible = eligible.filter(active=True, module__in=enabled)
    cadences = list(eligible)
    if not cadences:
        return []
    first_configured = min(c.configured_at for c in cadences)
    records = Activity.objects.filter(
        room=room, module__in={c.module for c in cadences}, voided=False, status="done",
    ).filter(possible_completions(first_configured))
    if any(c.module == "inventory" for c in cadences):
        from care.inventory.supplies import visible_records
        records = visible_records(member, records)
    by_module = defaultdict(list)
    for activity in records:
        by_module[activity.module].append(activity)
    result = [state(c, room, records=by_module[c.module], enabled=c.module in enabled) for c in cadences]
    return sorted(result, key=lambda row: (row["paused"], row["next_due"], row["cadence"].title))


@transaction.atomic
def save(member, form, cadence_id=None):
    member = services.fresh_member(member)
    services.require_manager(member)
    if not form.is_valid():
        raise ValidationError("활동과 반복 간격을 확인해 주세요.")
    data = form.cleaned_data
    key, field, value, _ = data["selection"]
    services.require_module(member, key, adding=cadence_id is None)
    current = CareCadence.objects.select_for_update().get(pk=cadence_id, room=member.room) if cadence_id else CareCadence(room=member.room)
    if cadence_id and current.version != data.get("version"):
        raise services.Conflict("다른 사람이 반복 알림을 바꿨어요. 새로고침한 뒤 다시 확인해 주세요.")
    same = CareCadence.objects.filter(room=member.room, module=key)
    if key != "sleep":
        same = same.filter(variant_field=field, variant_value=value)
    if cadence_id:
        same = same.exclude(pk=cadence_id)
    if same.exists():
        raise ValidationError("이 활동의 반복 알림이 이미 있어요. 기존 알림을 고쳐 주세요.")
    old_due = state(current, member.room)["next_due"] if cadence_id else None
    reset = not cadence_id or (key, field, value, data["interval"], data["unit"], data["first_due"]) != (
        current.module, current.variant_field, current.variant_value, current.interval, current.unit, old_due)
    current.module, current.variant_field, current.variant_value = key, field, value
    current.title, current.interval, current.unit, current.active = data["title"], data["interval"], data["unit"], data["active"]
    if reset:
        current.first_due = data["first_due"]
        current.configured_at = timezone.now()
        current.snoozed_until = current.snoozed_at = None
    current.version += 1 if cadence_id else 0
    current.full_clean()
    current.save()
    services.bump(member.room, member, "cadence.updated" if cadence_id else "cadence.created", {"cadence_id": str(current.pk)})
    return current


@transaction.atomic
def snooze(member, cadence_id, version, until):
    member = services.fresh_member(member)
    services.require_manager(member)
    current = CareCadence.objects.select_for_update().get(pk=cadence_id, room=member.room)
    if current.version != version:
        raise services.Conflict("반복 알림이 바뀌었어요. 최신 내용을 먼저 확인해 주세요.")
    services.require_module(member, current.module)
    today = services.local_date(member.room)
    if not today < until <= today + timedelta(days=366):
        raise ValidationError("내일부터 1년 안의 날짜를 선택해 주세요.")
    if not current.active or not member.room.module_settings.filter(key=current.module, enabled=True).exists():
        raise ValidationError("꺼 둔 기능이나 알림이에요. 켠 뒤에 미뤄 주세요.")
    current.snoozed_until, current.snoozed_at = until, timezone.now()
    current.version += 1
    current.save(update_fields=["snoozed_until", "snoozed_at", "version"])
    services.bump(member.room, member, "cadence.snoozed", {"cadence_id": str(current.pk), "until": until.isoformat()})
    return current
