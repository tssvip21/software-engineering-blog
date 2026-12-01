"""Run opt-in automatic recording for the lifetime of a persistent app server."""
import atexit
import logging
import threading
import time
from datetime import timedelta

from django.db import DatabaseError, InterfaceError, close_old_connections, connection, connections, transaction
from django.db.models import F, Q
from django.utils import timezone

logger = logging.getLogger(__name__)
_worker = None
_start_lock = threading.Lock()
RECHECK_INTERVAL = timedelta(seconds=30)


def due_rule_condition(at):
    """An unchecked rule or one whose recheck interval elapsed by this instant."""
    return Q(last_checked_at__isnull=True) | Q(last_checked_at__lte=at - RECHECK_INTERVAL)


def _note_failure(rule_id, version, last_checked_at, *, now):
    """Back off one failed attempt without replacing a newer successful check."""
    from care.models import AutomaticRecordRule

    try:
        with transaction.atomic():
            query = AutomaticRecordRule.objects.filter(
                pk=rule_id, enabled=True, version=version, last_checked_at=last_checked_at,
            )
            # Failure bookkeeping must not wait behind a concurrent reconfiguration.
            query = query.select_for_update(
                skip_locked=connection.features.has_select_for_update_skip_locked,
            )
            rule = query.only("id", "last_error").first()
            if rule is not None:
                AutomaticRecordRule.objects.filter(pk=rule.pk).update(
                    last_checked_at=now,
                    last_error=rule.last_error or "자동 기록을 잠시 처리하지 못했어요. 다음 실행에서 다시 확인해요.",
                )
    except (DatabaseError, InterfaceError):
        # A disconnected database cannot retain the backoff. The next cycle retries.
        pass


def run_cycle(*, budget_seconds=None, max_days=366, room_id=None, now=None, force=False):
    from care.models import AutomaticRecordRule
    from care.services.automation import catch_up_rule

    total = {"created": 0, "errors": 0}
    deadline = time.monotonic() + max(0, budget_seconds) if budget_seconds is not None else None
    # Older checks lead each cycle so a bounded serverless run continues with
    # the next rules instead of repeatedly spending its budget on the first room.
    rules = AutomaticRecordRule.objects.filter(enabled=True, room__archived_at__isnull=True)
    if not force:
        rules = rules.filter(due_rule_condition(now or timezone.now()))
    if room_id is not None:
        rules = rules.filter(room_id=room_id)
    rules = rules.order_by(F("last_checked_at").asc(nulls_first=True), "id").values_list(
        "pk", "version", "last_checked_at",
    )
    for rule_id, version, last_checked_at in rules.iterator():
        if deadline is not None and time.monotonic() >= deadline:
            break
        try:
            result = catch_up_rule(rule_id, max_days=max_days, deadline=deadline,
                                   now=now, force=force, skip_locked=True)
            for key in total:
                total[key] += result[key]
        except Exception:
            # One room's invalid settings or a transient lock must not stop the
            # other rooms. Atomic generation rolls back and retries next cycle.
            logger.error("Automatic record generation failed; retrying next cycle")
            _note_failure(rule_id, version, last_checked_at, now=now or timezone.now())
            total["errors"] += 1
    return total


def start_worker(*, interval=30):
    """Start once per server process, after migrations; safe across replicas."""
    global _worker
    with _start_lock:
        if _worker is not None and _worker[0].is_alive():
            return _worker[1]
        stop = threading.Event()

        def loop():
            while not stop.is_set():
                try:
                    close_old_connections()
                    run_cycle()
                except Exception:
                    logger.error("Automatic record worker will retry")
                finally:
                    connections.close_all()
                stop.wait(max(5, min(60, interval)))

        thread = threading.Thread(target=loop, name="petnote-automatic-records", daemon=True)
        _worker = (thread, stop)
        thread.start()
        atexit.register(stop.set)
        return stop
