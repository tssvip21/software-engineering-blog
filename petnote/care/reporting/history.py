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
    return (Q(occurred_at__gte=one_day_before) | Q(ended_at__gt=cutoff) | Q(payload__minutes__isnull=True) | Q(payload__minutes=None)
            | ~Q(payload__minutes__regex=r"^[0-9]{1,3}([.][0-9]+)?$"))


def sleep_comparison_candidates(lower, upper, now):
    # The quality counter covers recorded history as of now, even for a report
    # ending earlier. Durations after the report can never add minutes or IDs,
    # but an unmeasured or as-yet unfinished observation still affects quality.
    in_history = Q(occurred_at__lt=upper) & possible_older_interval(lower)
    later_quality = Q(occurred_at__gte=upper) & possible_older_interval(now)
    return in_history | later_quality


def manual_weight_rows(query, now):
    return (query.filter(status="done", occurred_at__lte=now)
                .filter(Q(ended_at__isnull=True) | Q(ended_at__lte=now))
                .filter(Q(payload___provenance__source__isnull=True) | Q(payload___provenance__source=None)
                        | ~Q(payload___provenance__source="automatic"))
                .order_by("-occurred_at", "-created_at", "-id"))


def latest_weight_rows(query, now):
    """Last manual candidate for weight and for a separate body-condition score."""
    observed = manual_weight_rows(query, now)
    with_score = (observed.filter(payload__bcs__isnull=False)
                  .exclude(payload__bcs=None).exclude(payload__bcs__in=["", False]).exclude(payload__bcs=0))
    return observed.values("pk")[:1], with_score.values("pk")[:1]


def recover_legacy_measurements(rows, query, now, upper):
    """An invalid latest candidate may mask an earlier real weight or independently valid BCS."""
    from .module_reports import WEIGHT, body_condition_score, chronology, weight_kg

    observations = sorted((row for row in rows if row.module == "weight" and row.status == "done"
                           and not row.voided and row.occurred_at < upper and row.occurred_at <= now
                           and (not row.ended_at or row.ended_at <= now)
                           and (row.payload.get("_provenance") or {}).get("source") != "automatic"),
                          key=chronology, reverse=True)
    if not observations:
        return []
    missing_weight = weight_kg(observations[0]) is None
    latest_score = next((row for row in observations if row.payload.get("bcs")), None)
    missing_score = latest_score is not None and body_condition_score(latest_score) is None
    if not missing_weight and not missing_score:
        return []

    found = []
    known_ids = {row.pk for row in observations}
    candidates = Q()
    if missing_weight:
        candidates |= Q(payload__unit__in=list(WEIGHT), payload__has_key="weight")
    if missing_score:
        candidates |= Q(payload__has_key="bcs")
    for row in manual_weight_rows(query.filter(candidates), now).iterator(chunk_size=64):
        restores_weight = missing_weight and weight_kg(row) is not None
        restores_score = missing_score and body_condition_score(row) is not None
        if (restores_weight or restores_score) and row.pk not in known_ids:
            found.append(row)
        missing_weight = missing_weight and not restores_weight
        missing_score = missing_score and not restores_score
        if not missing_weight and not missing_score:
            break
    return found


def report_records(query, *, room, enabled, start, end, days, now, today, weight_detail=False, integrated_only=False):
    # Imports stay local because module_reports calls this loader after defining
    # the canonical unit conversions used to select valid measurements.
    from .module_reports import WEIGHT, body_condition_score, weight_kg

    lower, upper = bounds(room, start-timedelta(days=days), end)
    query = query.filter(Q(ended_at__isnull=True) | Q(ended_at__lte=now))
    needed = Q(occurred_at__gte=lower, occurred_at__lt=upper)

    # Today's explicit observations are intentionally shown even when the user
    # is reading an older report. Other records after its end stay outside it.
    if not integrated_only:
        today_lower, today_upper = bounds(room, today, today)
        needed |= Q(module__in=("observation", "toilet"), payload__condition="different",
                    occurred_at__gte=today_lower, occurred_at__lt=today_upper)

    weights = []
    if "weight" in enabled:
        weight_query = query.filter(module="weight", occurred_at__lt=upper).order_by("occurred_at", "created_at", "id")
        weights = list(weight_query.filter(occurred_at__gte=lower))

        def is_measured(row):
            return ((row.payload.get("_provenance") or {}).get("source") != "automatic"
                    and weight_kg(row) is not None)

        measured = [row for row in weights if is_measured(row)]
        # A historic row contributes only if it supplies one of the last three
        # measurements or the last independent BCS. Validate legacy payloads in
        # date order without materializing a pet's entire measurement history.
        need_scores = room.species in ("dog", "cat") and not any(
            (row.payload.get("_provenance") or {}).get("source") != "automatic"
            and body_condition_score(row) is not None for row in weights
        )
        older = manual_weight_rows(weight_query.filter(occurred_at__lt=lower), now)
        recovered = {}
        if len(measured) < 3:
            candidates = older.filter(payload__unit__in=list(WEIGHT), payload__has_key="weight")
            for row in candidates.iterator(chunk_size=32):
                if weight_kg(row) is not None:
                    recovered[row.pk] = row
                    measured.insert(0, row)
                    if len(measured) == 3:
                        break
        if need_scores:
            candidates = (older.filter(payload__has_key="bcs").exclude(payload__bcs=None)
                          .exclude(payload__bcs__in=["", False]).exclude(payload__bcs=0))
            for row in candidates.iterator(chunk_size=32):
                if body_condition_score(row) is not None:
                    recovered[row.pk] = row
                    break
        weights = list(recovered.values()) + weights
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
        rest_lower = lower - timedelta(days=3)
        if integrated_only:
            needed |= Q(module="sleep", occurred_at__gte=rest_lower, occurred_at__lt=upper)
        else:
            needed |= Q(module="sleep") & sleep_comparison_candidates(rest_lower, upper, now)
    if "inventory" in enabled and not integrated_only:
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
