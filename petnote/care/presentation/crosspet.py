"""Bounded, permission-filtered activity previews for a page of rooms."""
from zoneinfo import ZoneInfo

from django.db.models import Exists, OuterRef
from django.urls import reverse

from care.inventory.supplies import filter_rows, visible_records
from care.models import Activity
from care.modules import MODULES
from care.reporting.stats import bounds


def with_activity_flags(memberships, now):
    """Probe the indexed status for each room on this page before fetching any payloads."""
    activities = Activity.objects.filter(room_id=OuterRef("room_id"), voided=False)
    past = activities.filter(occurred_at__lte=now)
    return memberships.annotate(has_active=Exists(past.filter(status="active")),
                                has_recent=Exists(past.filter(status="done")),
                                has_planned=Exists(activities.filter(status="planned")))


def _links(rows, member, zone):
    links = []
    for pk, module, at, source, result in rows:
        label = MODULES[module].name
        if source == "automatic":
            label += " · 자동 기록(확인 전)"
        elif source == "confirmed":
            label += " · 직접 확인됨"
        if module == "medication" and result == "skipped":
            label += " · 미투약"
        links.append({"title": label, "local": at.astimezone(zone).strftime("%m.%d %H:%M %Z"),
                      "url": reverse("record_detail", args=[member.room_id, pk])})
    return links


def record_preview(member, day, now):
    preview = {"planned": [], "ongoing_count": 0, "ongoing": [], "recent": []}
    if not (member.has_active or member.has_recent or member.has_planned):
        return preview
    records = visible_records(member, Activity.objects.filter(voided=False))
    zone = ZoneInfo(member.room.timezone)
    if member.has_planned:
        lower, upper = bounds(member.room, day, day)
        planned = records.filter(status="planned", occurred_at__gte=lower, occurred_at__lt=upper)
        planned = planned.only("pk", "room_id", "module", "payload", "note", "created_at", "occurred_at")
        preview["planned"] = filter_rows(member, planned.order_by("occurred_at", "pk")[:4])
    past = records.filter(occurred_at__lte=now).order_by("-occurred_at", "pk")
    fields = ("pk", "module", "occurred_at", "payload___provenance__source", "payload__result")
    if member.has_active:
        active = past.filter(status="active")
        rows = list(active.values_list(*fields)[:4])
        preview["ongoing_count"] = len(rows) if len(rows) < 4 else active.count()
        preview["ongoing"] = _links(rows[:3], member, zone)
    if member.has_recent:
        preview["recent"] = _links(past.filter(status="done").values_list(*fields)[:3], member, zone)
    return preview
