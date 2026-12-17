"""Authorized record-card data shared by page and fragment rendering."""

from urllib.parse import urlencode, urlsplit

from django.urls import reverse

from care import services
from care.modules import MODULES, record_summary
from care.services.record_visibility import prepare_routine_versions, shared_record_text


def record_card(activity, member, *, hidden_names=None, versions=None):
    from care.inventory.supplies import hidden_stock_names, require_record_access
    if activity.module == "inventory" and hidden_names is None:
        hidden_names = hidden_stock_names(member)
    require_record_access(member, activity, hidden_names=hidden_names)
    activity.spec = MODULES[activity.module]
    activity.can_edit = services.can_edit_record(member, activity, hidden_names=hidden_names) and not activity.voided
    payload, activity.shared_note = shared_record_text(member, activity.module, activity.payload, activity.note, versions=versions, recorded_at=activity.created_at)
    activity.shared_payload = payload
    activity.brief = record_summary(activity.module, payload)
    if activity.module == "medication" and activity.status == "planned" and payload.get("result") == "given":
        activity.brief = activity.brief.removesuffix("투약함") + "투약 예정"
    activity.display_status = "취소됨" if activity.voided else activity.get_status_display()
    origin = payload.get('_provenance') or {}
    activity.origin_label = {'automatic': '자동 기록 · 확인 전', 'confirmed': '자동 기록 · 직접 확인됨'}.get(origin.get('source'), '')
    activity.scheduled_time = origin.get('time_basis') == 'scheduled'
    if activity.origin_label and not activity.voided:
        activity.display_status = activity.origin_label
    return activity


def record_cards(activities, member):
    activities = list(activities)
    from care.inventory.supplies import hidden_stock_names
    hidden = hidden_stock_names(member) if any(row.module == "inventory" for row in activities) else set()
    versions = prepare_routine_versions(member, ((row.module, row.payload) for row in activities))
    return [record_card(row, member, hidden_names=hidden, versions=versions) for row in activities]


def routine_reference(activity, member):
    """Read the name permitted for this linked item's date, including older versions."""
    from care.models import RoutineRun
    from care.services.completion import safe_title
    if 'routine_run' in activity._state.fields_cache:
        link = getattr(activity, 'routine_run', None)
    else:
        link = RoutineRun.objects.filter(activity=activity).select_related('item__routine').first()
    if link is None or link.item.module != activity.module or link.item.routine.room_id != member.room_id:
        return None
    recorded = activity.payload if isinstance(activity.payload, dict) else {}
    if '_schedule' in recorded:
        version = (link.item.routine.versions.filter(effective_on__lte=link.date, created_at__lte=activity.created_at)
                   .values_list('snapshot', flat=True).first())
    else:
        version = services.effective_routine(link.item.routine, link.date)
    title = safe_title(member, version) if version else '공유된 루틴 활동'
    return {'date': link.date, 'name': title, 'item_id': str(link.item_id)}


def record_return(request, room):
    value = request.POST.get("return_to", request.GET.get("return_to", ""))
    fallback = reverse("records", args=[room.pk])
    if not isinstance(value, str) or len(value) > 3000 or any(ord(c) < 32 for c in value) or "\\" in value:
        return fallback
    try:
        parsed = urlsplit(value)
    except ValueError:
        return fallback
    if parsed.scheme or parsed.netloc or parsed.path != fallback:
        return fallback
    return parsed.path + ("?" + parsed.query if parsed.query else "")


def with_return(path, return_to):
    return path + ("&" if "?" in path else "?") + urlencode({"return_to": return_to})


WEEKDAYS = "월화수목금토일"


def day_groups(items, matching, room):
    """Group one page of records by local date, with a whole-day total in each header.

    Totals read every matching record of those dates, so a day split across
    pages still shows its full count and amounts.
    """
    from collections import OrderedDict
    from datetime import datetime, time, timedelta
    from zoneinfo import ZoneInfo

    from care.reporting.display_values import display_kind, measure
    from care.reporting.module_reports import mass_amount, weight_kg
    from care.reporting.observations import measured_water_ml

    tz = ZoneInfo(room.timezone)
    groups = OrderedDict()
    for activity in items:
        groups.setdefault(activity.occurred_at.astimezone(tz).date(), []).append(activity)
    if not groups:
        return []
    first, last = min(groups), max(groups)
    lower = datetime.combine(first, time.min, tz)
    upper = datetime.combine(last + timedelta(days=1), time.min, tz)
    totals = {}
    rows = matching.filter(occurred_at__gte=lower, occurred_at__lt=upper, voided=False, status="done").select_related(None).prefetch_related(None).only(
        "id", "module", "payload", "nutrition", "occurred_at")
    for row in rows.order_by("occurred_at"):
        day = row.occurred_at.astimezone(tz).date()
        if day not in groups:
            continue
        entry = totals.setdefault(day, OrderedDict()).setdefault(row.module, {"count": 0, "amount": None, "unit": ""})
        entry["count"] += 1
        amount, unit = None, ""
        if row.module in ("meal", "treat"):
            amount, unit = mass_amount(row), "g"
        elif row.module == "drink":
            amount, unit = measured_water_ml(row), "ml"
        elif row.module in ("walk", "play", "training"):
            amount, unit = row.payload.get("minutes"), "분"
        elif row.module == "weight":
            weight = weight_kg(row)
            if weight is not None:
                entry.update(amount=weight, unit="kg", last=True)
            continue
        if amount not in (None, ""):
            try:
                from decimal import Decimal
                entry["amount"] = (entry["amount"] or 0) + Decimal(str(amount))
                entry["unit"] = unit
            except ArithmeticError:
                pass
    result = []
    for day, activities in groups.items():
        parts = []
        for module, entry in (totals.get(day) or {}).items():
            name = MODULES[module].name if module in MODULES else module
            if entry.get("last"):
                parts.append(f"{name} {measure(entry['amount'], 'kg', kind='weight').text}")
                continue
            text = f"{name} {entry['count']}회"
            if entry["amount"] is not None:
                text += f" {measure(entry['amount'], entry['unit'], kind=display_kind(module)).text}"
            parts.append(text)
        result.append({"date": day, "label": f"{day.month}월 {day.day}일 ({WEEKDAYS[day.weekday()]})",
                       "summary": " · ".join(parts), "items": activities})
    return result
