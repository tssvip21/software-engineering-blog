"""Generate due opt-in routine records, including occurrences missed while offline."""
import time

from django.core.management.base import BaseCommand
from django.db import connections

from care.models import AutomaticRecordRule
from care.services.automation import catch_up_room


class Command(BaseCommand):
    help = "선택한 루틴의 자동 기록을 생성합니다. --loop는 백그라운드 작업자용입니다."

    def add_arguments(self, parser):
        parser.add_argument("--loop", action="store_true")
        parser.add_argument("--interval", type=int, default=30)
        parser.add_argument("--room", default=None)
        parser.add_argument("--max-days", type=int, default=366)

    def handle(self, *args, **options):
        interval = max(5, min(60, options["interval"]))
        while True:
            # call_command() may run inside a caller-owned transaction. Its
            # connection must remain open until that transaction has finished.
            for connection in connections.all(initialized_only=True):
                if not connection.in_atomic_block:
                    connection.close_if_unusable_or_obsolete()
            query = AutomaticRecordRule.objects.filter(enabled=True, room__archived_at__isnull=True)
            if options["room"]:
                query = query.filter(room_id=options["room"])
            total = {"created": 0, "errors": 0}
            for room_id in query.values_list("room_id", flat=True).distinct():
                result = catch_up_room(room_id, max_days=options["max_days"], force=True)
                for key in total:
                    total[key] += result[key]
            self.stdout.write(f"자동 기록 {total['created']}건 생성, 확인 필요 {total['errors']}건")
            if not options["loop"]:
                return
            try:
                time.sleep(interval)
            except KeyboardInterrupt:
                return
