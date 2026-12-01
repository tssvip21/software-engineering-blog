"""Load the history needed by a report without decoding unrelated old records."""
from datetime import timedelta, timezone

from django.db.models import Q

from .stats import bounds


def possible_older_interval(cutoff):
    """A duration below 1,000 minutes cannot span a full day.

    Unusual encodings, unmeasured intervals and long legacy observations stay
    in Python, where existing validation and missing-value rules are applied.
    The UTC subtraction is independent of local daylight-saving transitions.
    """
    one_day_before = cutoff.astimezone(timezone.utc) - timedelta(days=1)
    return (Q(occurred_at__gte=one_day_before) | Q(payload__minutes__isnull=True) | Q(payload__minutes=None)
            | ~Q(payload__minutes__regex=r"^[0-9]{1,3}([.][0-9]+)?$"))


def latest_weight_rows(query, now):
    """Last manual weight and last nonempty body-condition score at a cutoff."""
    observed = (query.filter(status="done", occurred_at__lte=now)
                .filter(Q(ended_at__isnull=True) | Q(ended_at__lte=now))
                .filter(Q(payload___provenance__source__isnull=True) | Q(payload___provenance__source=None)
                        | ~Q(payload___provenance__source="automatic"))
                .order_by("-occurred_at", "-created_at", "-id"))
    with_score = (observed.filter(payload__bcs__isnull=False)
                  .exclude(payload__bcs=None).exclude(payload__bcs__in=["", False, 0]))
    return observed.values("pk")[:1], with_score.values("pk")[:1]


def report_records(query, *, room, enabled, start, end, days, now, today, weight_detail=False):
    # Imports stay local because module_reports calls this loader after defining
    # the canonical unit conversions used to select valid measurements.
    from .module_reports import WEIGHT, value

    lower, upper = bounds(room, start-timedelta(days=days), end)
    query = query.filter(Q(ended_at__isnull=True) | Q(ended_at__lte=now))
    needed = Q(occurred_at__gte=lower, occurred_at__lt=upper)

    # Today's explicit observations are intentionally shown even when the user
    # is reading an older report. Other records after its end stay outside it.
    today_lower, today_upper = bounds(room, today, today)
    needed |= Q(module__in=("observation", "toilet"), payload__condition="different",
                occurred_at__gte=today_lower, occurred_at__lt=today_upper)

    weights = []
    if "weight" in enabled:
        weight_query = query.filter(module="weight", occurred_at__lt=upper).order_by("occurred_at", "created_at", "id")
        weights = list(weight_query.filter(occurred_at__gte=lower))

        def is_measured(row):
            return ((row.payload.get("_provenance") or {}).get("source") != "automatic"
                    and value(row.payload.get("weight")) and row.payload.get("unit") in WEIGHT)

        measured = [row for row in weights if is_measured(row)]
        # The full history contributes at most the last three real measurements
        # and the most recent body-condition score. If either is still missing,
        # retain the original fallback (including incomplete historic records).
        has_scored_measurement = any(
            str(row.payload.get("bcs")) in ("1", "2", "3", "4", "5", "6", "7", "8", "9")
            and row.payload.get("bcs_by") in ("guardian", "vet") for row in measured
        )
        if len(measured) < 3 or (room.species in ("dog", "cat") and not has_scored_measurement):
            older = list(weight_query.filter(occurred_at__lt=lower))
            weights = older + weights
            measured = [row for row in older if is_measured(row)] + measured
        if len(measured) < 2 and weight_detail:
            return weights
        if len(measured) >= 2:
            before, recent = measured[-2].occurred_at, measured[-1].occurred_at
            interval = Q(module__in=("meal", "treat", "walk", "play", "training", "observation", "reproduction"),
                         occurred_at__gt=before, occurred_at__lte=recent)
            if weight_detail:
                return weights + list(query.filter(interval))
            needed |= interval
            # Older intervals can cross the first measurement, including legacy
            # entries with a duration in the payload and no recorded end.
            needed |= (Q(module__in=("walk", "play", "training"), occurred_at__lt=recent)
                       & ((Q(ended_at__isnull=True) & possible_older_interval(before)) | Q(ended_at__gt=before)))

    # Integrated activity splits actual intervals across midnight. Keep the
    # preceding day's starts, matching that calculation's supported window.
    needed |= Q(module__in=("walk", "play", "training"),
                occurred_at__gte=lower-timedelta(days=1), occurred_at__lt=upper)
    if "sleep" in enabled:
        # Include the integrated rest window and older uncertain or long
        # durations for midnight overlaps and missing-measurement counters.
        needed |= Q(module="sleep") & possible_older_interval(lower-timedelta(days=3))
    if "inventory" in enabled:
        # The ledger needs opening balances, earlier stocktakes and unknown use.
        # An unlinked meal never becomes stock usage retroactively. Keep malformed
        # explicit links too, so their existing validation issues remain visible.
        needed |= Q(module="inventory", occurred_at__lt=upper)
        needed |= Q(module__in=("meal", "treat", "medication", "hygiene", "cleaning"),
                    payload__has_key="_stock", occurred_at__lt=upper)

    selected = query.filter(needed)
    if "weight" in enabled:
        selected = selected.exclude(module="weight")
    return weights + list(selected.order_by("occurred_at", "created_at", "id"))
