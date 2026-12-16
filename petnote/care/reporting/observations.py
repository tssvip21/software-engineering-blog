"""Validated cross-module measurements used by detail and comparison statistics."""
from collections import defaultdict
from datetime import timedelta, timezone
from decimal import Decimal, InvalidOperation


def value(raw, *, negative=False):
    try:
        result = Decimal(str(raw))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return result if result.is_finite() and (negative or result >= 0) else None


def walk_distance_km(row):
    payload = row.payload
    gps = payload.get("_gps")
    if gps is not None and (not isinstance(gps, dict) or gps.get("complete") is not True):
        return None
    amount, unit = value(payload.get("distance")), payload.get("distance_unit")
    if amount is None or unit not in ("m", "km"):
        return None
    return amount / 1000 if unit == "m" else amount


def interval_cutoffs(lower):
    # Limits are elapsed minutes, not civil days. A local day can be shorter
    # than 24 hours at a daylight-saving transition.
    start = lower.astimezone(timezone.utc)
    return start - timedelta(hours=24), start - timedelta(hours=72)


def completed_interval(row, now):
    """Observed half-open interval in UTC seconds, including legacy duration-only records."""
    if row.payload.get("_entry_kind") == "schedule":
        return None
    minutes = value(row.payload.get("minutes"))
    if minutes is None:
        return None
    begin = row.occurred_at.timestamp()
    finish = row.ended_at.timestamp() if row.ended_at else begin + float(minutes) * 60
    return (begin, finish) if begin < finish <= now.timestamp() else None

def measured_water_ml(row):
    if row.payload.get("kind") != "measured":
        return None
    amount, unit = value(row.payload.get("amount")), row.payload.get("unit")
    if amount is None or unit not in ("l", "ml"):
        return None
    return amount * 1000 if unit == "l" else amount


def food_group(row):
    return str(row.payload.get("product_id") or row.payload.get("food_name") or row.pk)


def offered_quantities(rows):
    totals = defaultdict(Decimal)
    names = {}
    for row in rows:
        unit, amount = row.payload.get("unit"), value(row.payload.get("quantity"))
        if amount is None or unit not in ("g", "kg", "oz", "ml", "piece"):
            continue
        if unit in ("g", "kg", "oz"):
            amount *= {"g": Decimal(1), "kg": Decimal(1000), "oz": Decimal("28.349523125")}[unit]
            unit = "g"
        key = (unit, food_group(row) if unit == "piece" else "")
        totals[key] += amount
        names[key] = str(row.payload.get("food_name") or "제품 미상") if unit == "piece" else ""
    return [(unit, names[(unit, identity)], totals[(unit, identity)]) for unit, identity in sorted(totals)]
