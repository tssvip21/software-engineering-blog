"""Generate due opt-in routine records, including occurrences missed while offline."""
import time

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, InterfaceError, connections

from care.services.automatic_worker import run_cycle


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
            try:
                # call_command() may run inside a caller-owned transaction. Its
                # connection must remain open until that transaction has finished.
                for connection in connections.all(initialized_only=True):
                    if not connection.in_atomic_block:
                        connection.close_if_unusable_or_obsolete()
                total = run_cycle(room_id=options["room"] or None,
                                  max_days=options["max_days"], force=True)
            except (DatabaseError, InterfaceError):
                if not options["loop"]:
                    raise CommandError("자동 기록 작업이 데이터베이스에 연결하지 못했어요. 잠시 후 다시 실행해 주세요.") from None
                self.stderr.write("자동 기록 작업이 데이터베이스에 연결하지 못했어요. 다음 실행에서 다시 확인해요.")
            else:
                self.stdout.write(f"자동 기록 {total['created']}건 생성, 확인 필요 {total['errors']}건")
            if not options["loop"]:
                return
            try:
                time.sleep(interval)
            except KeyboardInterrupt:
                return
