"""Day-by-day values for the last two weeks, shown beside each detail card.

Read-only and separate from the period comparison: it reads the visible,
completed, observed records of each day and reports what was written down.
A day without a record stays empty; nothing is filled in or estimated.
"""
from collections import OrderedDict, defaultdict
from datetime import datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.db.models import Q
from django.utils import timezone

from care import services
from care.models import Activity
from care.modules import MODULES, compact, stat_text

WEEKDAYS = "월화수목금토일"
CLOCK_MODULES = ("meal", "treat", "walk", "play", "training", "sleep")
CONDITION_MODULES = ("observation", "toilet")
GRID_MODULES = frozenset(("weight", "water", *CLOCK_MODULES, *CONDITION_MODULES))
CARD_ROWS = {
    "weight": ("weight",),
    "balance": ("meal_g", "meal_eaten", "treat_g", "activity_min", "rest_min", "water_ml"),
    "pattern": tuple("first_" + m for m in CLOCK_MODULES),
}


def recent_days(member, end, days=14):
    from care.inventory.supplies import filter_rows
    from .integrated import actual_time, interval_points
    from .observations import interval_cutoffs
    from .module_reports import eligible, mass_amount, value, weight_kg
    from .observations import measured_water_ml

    room = member.room
    tz = ZoneInfo(room.timezone)
    now = timezone.now()
    first = end - timedelta(days=days - 1)
    # Read only modules that can supply grid values or interval overlap.
    allowed = GRID_MODULES.intersection(services.visible_modules(member))
    lower = datetime.combine(first, time.min, tz)
    upper = datetime.combine(end + timedelta(days=1), time.min, tz)
    activity_lower, rest_lower = interval_cutoffs(lower)
    query = Activity.objects.filter(room=room, module__in=allowed, voided=False, status="done",
                                    occurred_at__lt=upper).only(
        "id", "room_id", "module", "payload", "note", "status", "voided",
        "occurred_at", "created_at", "ended_at",
    ).filter(
        Q(occurred_at__gte=lower)
        | Q(module__in=("walk", "play", "training"), occurred_at__gte=activity_lower)
        | Q(module="sleep", occurred_at__gte=rest_lower)
    )
    rows = filter_rows(member, eligible(list(query), room.pk, allowed, now))
    rows = [a for a in rows if (a.payload.get("_provenance") or {}).get("source") != "automatic"]

    sums = defaultdict(lambda: defaultdict(Decimal))
    seen = defaultdict(set)
    weights, first_times, states = {}, defaultdict(dict), defaultdict(lambda: defaultdict(set))
    labels = {}
    for a in rows:
        day = a.occurred_at.astimezone(tz).date()
        if not first <= day <= end:
            continue
        if a.module == "weight":
            kg = weight_kg(a)
            if kg is not None:
                weights[day] = kg
        if a.module in ("meal", "treat"):
            given, eaten = mass_amount(a), mass_amount(a, consumed=True)
            name = "meal" if a.module == "meal" else "treat"
            if given is not None:
                key = name + "_g"
                sums[key][day] += given
                seen[key].add(day)
            if eaten is not None and a.module == "meal":
                sums["meal_eaten"][day] += eaten
                seen["meal_eaten"].add(day)
        if a.module == "water":
            ml = measured_water_ml(a)
            if ml is not None:
                sums["water_ml"][day] += ml
                seen["water_ml"].add(day)
        if (a.module in CLOCK_MODULES and actual_time(a, tz)
                and (a.module != "sleep" or value(a.payload.get("minutes")) is not None)):
            local = a.occurred_at.astimezone(tz)
            first_times[a.module].setdefault(day, local.strftime("%H:%M"))
        if a.module in CONDITION_MODULES and a.payload.get("condition") in ("usual", "different"):
            category = a.payload.get("category") or a.payload.get("kind") or a.module
            spec = MODULES.get(a.module)
            choices = {f.key: dict(f.choices) for f in spec.fields} if spec else {}
            field = "category" if a.module == "observation" else "kind"
            labels["cond:" + a.module + ":" + str(category)] = str(choices.get(field, {}).get(category, category))
            states["cond:" + a.module + ":" + str(category)][day].add(a.payload["condition"])

    # Use the same observed-interval calculation as the comparison cards.
    for key, modules in (("activity_min", ("walk", "play", "training")), ("rest_min", ("sleep",))):
        points, _ = interval_points([a for a in rows if a.module in modules], tz, lower, upper, now)
        for point in points:
            sums[key][point["date"]] = point["value"]
            seen[key].add(point["date"])

    dates = [first + timedelta(days=i) for i in range(days)]
    table = OrderedDict()
    if weights:
        # A measured weight is shown as written; only totals are rounded.
        table["weight"] = {"label": "체중 (kg)", "values": {d: compact(v) for d, v in weights.items()}}
    names = {"meal_g": "급여량", "meal_eaten": "섭취량", "treat_g": "간식", "activity_min": "활동 시간",
             "rest_min": "휴식 시간", "water_ml": "마신 물"}
    units = {"meal_g": "g", "meal_eaten": "g", "treat_g": "g", "activity_min": "분", "rest_min": "분", "water_ml": "ml"}
    for key in CARD_ROWS["balance"]:
        if seen.get(key):
            table[key] = {"label": f"{names[key]} ({units[key]})", "values": {d: stat_text(sums[key][d]) for d in seen[key]}}
    for module in CLOCK_MODULES:
        if first_times.get(module):
            table["first_" + module] = {"label": MODULES[module].name + " 첫 기록", "values": dict(first_times[module])}
    for key, by_day in states.items():
        table[key] = {"label": labels[key], "values": {
            d: ("엇갈림" if s == {"usual", "different"} else "다름" if "different" in s else "같음") for d, s in by_day.items()},
            "flags": {d: ("mixed" if s == {"usual", "different"} else "diff" if "different" in s else "same") for d, s in by_day.items()}}
    return {"dates": dates, "rows": table}


def card_grid(grid, key, report):
    """The rows for one detail card, with each day marked as compared or not."""
    if not grid or key == "care":
        return None
    if key == "condition":
        keys = [k for k in grid["rows"] if k.startswith("cond:")]
    else:
        keys = [k for k in CARD_ROWS.get(key, ()) if k in grid["rows"]]
    if not keys:
        return None
    before = (report.get("previous_start"), report.get("previous_end"))
    recent = (report.get("start"), report.get("end"))

    def side(d):
        if recent[0] and recent[0] <= d <= recent[1]:
            return "recent"
        if before[0] and before[0] <= d <= before[1]:
            return "before"
        return ""

    last = grid["dates"][-1]
    # "older" marks the first week; phones show only the last seven days.
    days = [{"date": d, "label": f"{d.month}.{d.day}", "weekday": WEEKDAYS[d.weekday()], "side": side(d),
             "older": (last - d).days >= 7}
            for d in grid["dates"]]
    rows = []
    for k in keys[:6]:
        row = grid["rows"][k]
        rows.append({"label": row["label"], "cells": [
            {"text": row["values"].get(d["date"], ""), "side": d["side"], "older": d["older"],
             "flag": (row.get("flags") or {}).get(d["date"], "")}
            for d in days]})
    return {"days": days, "rows": rows}
