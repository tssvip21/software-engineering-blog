"""Run opt-in automatic recording for the lifetime of a persistent app server."""
import atexit
import logging
import threading
import time

from django.db import close_old_connections, connections
from django.db.models import F

logger = logging.getLogger(__name__)
_worker = None
_start_lock = threading.Lock()


def run_cycle(*, budget_seconds=None, max_days=366):
    from care.models import AutomaticRecordRule
    from care.services.automation import catch_up_rule

    total = {"created": 0, "errors": 0}
    deadline = time.monotonic() + max(0, budget_seconds) if budget_seconds is not None else None
    # Older checks lead each cycle so a bounded serverless run continues with
    # the next rules instead of repeatedly spending its budget on the first room.
    rule_ids = AutomaticRecordRule.objects.filter(enabled=True,
        room__archived_at__isnull=True).order_by(F("last_checked_at").asc(nulls_first=True), "id").values_list("pk", flat=True)
    for rule_id in rule_ids.iterator():
        if deadline is not None and time.monotonic() >= deadline:
            break
        try:
            result = catch_up_rule(rule_id, max_days=max_days, deadline=deadline)
            for key in total:
                total[key] += result[key]
        except Exception:
            # One room's invalid settings or a transient lock must not stop the
            # other rooms. Atomic generation rolls back and retries next cycle.
            logger.exception("Automatic record generation failed; retrying next cycle")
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
                    logger.exception("Automatic record worker will retry")
                finally:
                    connections.close_all()
                stop.wait(max(5, min(60, interval)))

        thread = threading.Thread(target=loop, name="petnote-automatic-records", daemon=True)
        _worker = (thread, stop)
        thread.start()
        atexit.register(stop.set)
        return stop
