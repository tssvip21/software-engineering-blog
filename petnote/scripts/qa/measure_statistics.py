"""Measure the same synthetic workloads against this or another PetNote checkout."""
import argparse
import io
import json
import statistics
import sys
import tempfile
import time
from contextlib import redirect_stdout
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from uuid import UUID


def measure(name, operation, activity_materialization_counter):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    operation()
    durations = []
    for _ in range(7):
        started = time.perf_counter()
        operation()
        durations.append(1000 * (time.perf_counter() - started))
    with activity_materialization_counter() as records, CaptureQueriesContext(connection) as queries:
        operation()
    return {"workload": name, "median_ms": round(statistics.median(durations), 3),
            "queries": len(queries), "materialized_rows": records["count"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, default=Path(__file__).resolve().parents[2],
                        help="PetNote directory containing manage.py")
    args = parser.parse_args()
    project = args.project.resolve()
    if not (project / "manage.py").is_file():
        parser.error("--project must contain manage.py")
    sys.path[:0] = [str(project), str(project / "scripts" / "qa")]
    import measure_backend as fixture

    with tempfile.TemporaryDirectory() as scratch:
        fixture.isolated_environment(Path(scratch))
        import django
        django.setup()
        from django.core.management import call_command
        from django.utils import timezone
        from care.models import Activity, Membership
        from care.reporting.integrated import clock_center
        from care.reporting.module_reports import build_report

        with patch.object(timezone, "now", new=lambda: fixture.FIXED_NOW):
            with redirect_stdout(io.StringIO()):
                call_command("migrate", verbosity=0)
                user, room, _, _ = fixture.seed_fixture(8000, 10, 3)
            member = Membership.objects.select_related("room").get(user=user, room=room)
            sleeps = [Activity(room=room, author=member, performer=member, module="sleep", status="done",
                               payload={"kind": "rest", "minutes": "30"},
                               occurred_at=fixture.FIXED_NOW - timedelta(days=400 + i // 100),
                               client_key=UUID(int=10000 + i)) for i in range(4000)]
            Activity.objects.bulk_create(sleeps, batch_size=250)
            times = [Decimal((i * 197) % 1440) + Decimal(i % 60) / 60 for i in range(90)]
            workloads = (
                ("sleep_comparison", lambda: build_report(member, 7, module="sleep", card_only=True)),
                ("five_cards", lambda: build_report(member, 7, integrated_only=True)),
                ("90_day_clock_median", lambda: clock_center(times)),
            )
            for name, operation in workloads:
                print(json.dumps(measure(name, operation, fixture.activity_materialization_counter)))


if __name__ == "__main__":
    main()
