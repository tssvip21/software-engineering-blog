"""Production-database races must preserve one occurrence and one correction."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time as day_time, timedelta
from queue import Queue
from threading import Barrier
import time
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.db import connection, connections, transaction
from django.test import TransactionTestCase

from care import services
from care.forms import RoomForm
from care.inventory.ledger import ledger, records_for
from care.models import (
    Activity,
    AutomaticBulkEdit,
    AutomaticOccurrence,
    Membership,
    Product,
    RecordPreset,
    Room,
    Routine,
    RoutineItem,
    RoutineRun,
)
from care.services import automation


class ConcurrentAutomationTests(TransactionTestCase):
    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("Requires independent PostgreSQL connections and row locks.")
        user = get_user_model().objects.create_user(username="automation_race_owner")
        form = RoomForm({"name": "자동 기록 검수", "species": "dog",
                         "timezone": "Asia/Seoul", "use_defaults": "on"})
        self.assertTrue(form.is_valid(), form.errors)
        self.room = services.create_room(user, form)
        self.owner = self.room.members.get(role="owner")
        self.day = services.local_date(self.room)-timedelta(days=1)
        origin = datetime.combine(self.day, day_time(7), ZoneInfo(self.room.timezone))
        self.run_at = origin+timedelta(hours=2)
        self.room.module_versions.update(effective_at=origin-timedelta(days=1))
        Activity.objects.create(room=self.room, author=self.owner, module="inventory",
            occurred_at=origin-timedelta(hours=1), status="done",
            payload={"item": "사료", "movement": "in", "quantity": "100", "unit": "g"})
        product = Product.objects.create(room=self.room, name="사료", category="meal",
            stock_item="사료", stock_unit="g", energy=380, energy_basis="100g", source="제품 표시")
        preset = RecordPreset.objects.create(room=self.room, module="meal", title="아침 제공량",
            product=product, data={"quantity": "10", "unit": "g", "food_name": "사료"})
        routine = Routine.objects.create(room=self.room, name="아침 급여", at=day_time(8),
            weekdays=list(range(7)), start_date=self.day, end_date=self.day, active=True)
        self.item = RoutineItem.objects.create(routine=routine, module="meal", preset=preset)
        self.rule = automation.configure_rule(self.owner, self.item.pk, enabled=True,
            preset_id=preset.pk, now=origin)

    def race(self, operation):
        """Release two independently connected requests waiting on the same room."""
        ready = Barrier(3)
        process_ids = Queue()

        def run():
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout = '8s'")
                    cursor.execute("SET statement_timeout = '12s'")
                    cursor.execute("SELECT pg_backend_pid()")
                    process_ids.put(cursor.fetchone()[0])
                ready.wait(timeout=10)
                return operation()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            with transaction.atomic():
                Room.objects.select_for_update().get(pk=self.room.pk)
                futures = [executor.submit(run) for _ in range(2)]
                ready.wait(timeout=10)
                pids = [process_ids.get(timeout=5) for _ in range(2)]
                self.assertEqual(len(set(pids)), 2)
                deadline = time.monotonic()+5
                while True:
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT pg_stat_clear_snapshot()")
                        cursor.execute("SELECT pid, wait_event_type FROM pg_stat_activity WHERE pid = ANY(%s)", [pids])
                        waiting = dict(cursor.fetchall())
                    if all(waiting.get(pid) == "Lock" for pid in pids):
                        break
                    self.assertLess(time.monotonic(), deadline,
                                    "Both automatic requests must contend for the real room lock.")
                    time.sleep(.01)
            return [future.result(timeout=15) for future in futures]

    def test_simultaneous_workers_create_one_occurrence_and_deduct_stock_once(self):
        self.room.refresh_from_db()
        revision = self.room.revision
        results = self.race(lambda: automation.catch_up_rule(
            self.rule.pk, now=self.run_at, max_days=1, force=True))

        self.assertEqual(sorted(result["created"] for result in results), [0, 1])
        self.assertEqual([result["errors"] for result in results], [0, 0])
        occurrence = AutomaticOccurrence.objects.get(rule=self.rule)
        self.assertEqual(occurrence.state, "generated")
        self.assertEqual(occurrence.day, self.day)
        self.assertEqual(Activity.objects.filter(room=self.room, module="meal").count(), 1)
        self.assertEqual(RoutineRun.objects.get(item=self.item, date=self.day).activity_id, occurrence.activity_id)
        self.assertEqual(occurrence.activity.revisions.count(), 1)
        self.assertEqual(ledger(records_for(self.room))["items"][0]["balance"], 90)
        self.room.refresh_from_db()
        self.assertEqual(self.room.revision, revision+1)

    def test_simultaneous_bulk_retries_return_one_result_and_apply_one_revision(self):
        self.assertEqual(automation.catch_up_rule(self.rule.pk, now=self.run_at, force=True)["created"], 1)
        batch, token = automation.preview_bulk(self.owner, self.rule.pk, start=self.day, end=self.day,
            changes={"quantity": "20"}, now=self.run_at+timedelta(minutes=1))
        occurrence = AutomaticOccurrence.objects.get(rule=self.rule)
        activity = occurrence.activity
        before_version, before_revisions = activity.version, activity.revisions.count()
        self.room.refresh_from_db()
        before_room_revision = self.room.revision

        def apply():
            member = Membership.objects.select_related("room").get(pk=self.owner.pk)
            return automation.apply_bulk(member, token, now=self.run_at+timedelta(minutes=2))

        results = self.race(apply)
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0]["count"], 1)
        self.assertEqual(results[0]["ids"], [str(activity.pk)])
        saved = AutomaticBulkEdit.objects.get(pk=batch.pk)
        self.assertIsNotNone(saved.applied_at)
        self.assertEqual(saved.result, results[0])
        activity.refresh_from_db()
        self.assertEqual(activity.payload["quantity"], "20")
        self.assertEqual(activity.version, before_version+1)
        self.assertEqual(activity.revisions.count(), before_revisions+1)
        self.assertEqual(AutomaticOccurrence.objects.filter(rule=self.rule).count(), 1)
        self.assertEqual(Activity.objects.filter(room=self.room, module="meal").count(), 1)
        self.assertEqual(ledger(records_for(self.room))["items"][0]["balance"], 80)
        self.room.refresh_from_db()
        self.assertEqual(self.room.revision, before_room_revision+1)
