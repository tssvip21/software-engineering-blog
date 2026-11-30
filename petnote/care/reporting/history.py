"""Load the history needed by a report without decoding unrelated old records."""
from datetime import timedelta

from django.db.models import Q

from .stats import bounds


def report_records(query, *, room, enabled, start, end, days, now, today):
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
        weights = list(query.filter(module="weight", occurred_at__lt=upper)
                       .order_by("occurred_at", "created_at", "id"))
        measured = [row for row in weights
                    if (row.payload.get("_provenance") or {}).get("source") != "automatic"
                    and value(row.payload.get("weight")) and row.payload.get("unit") in WEIGHT]
        if len(measured) >= 2:
            before, recent = measured[-2].occurred_at, measured[-1].occurred_at
            needed |= Q(module__in=("meal", "treat", "walk", "play", "training", "observation", "reproduction"),
                        occurred_at__gt=before, occurred_at__lte=recent)
            # Older intervals can cross the first measurement. A legacy interval
            # without an end has no safe database cutoff: preserve it for Python
            # to validate its recorded duration, including unusually long values.
            needed |= (Q(module__in=("walk", "play", "training"), occurred_at__lt=recent)
                       & (Q(ended_at__isnull=True) | Q(ended_at__gt=before)))

    # Integrated activity splits actual intervals across midnight. Keep the
    # preceding day's starts, matching that calculation's supported window.
    needed |= Q(module__in=("walk", "play", "training"),
                occurred_at__gte=lower-timedelta(days=1), occurred_at__lt=upper)
    if "sleep" in enabled:
        # Sleep comparisons retain all history for long legacy overlaps and their
        # existing missing-measurement counters; do not impose a duration guess.
        needed |= Q(module="sleep")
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
