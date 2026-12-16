"""Regression cases for real record editing, shared stock and stale forms."""
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from queue import Queue
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, connections, transaction
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from care import services
from care.demo_fixtures import record_data
from care.forms import CancelForm, RecordForm, RoomForm, RoutineForm
from care.inventory import supplies
from care.models import Activity, Membership, Product, Room
from care.modules import SELECTABLE_MODULES
from care.services import record_actions
from care.services.presets import PresetForm, save_preset

from .test_functional import CareCase


class BackendQualityTests(CareCase):
    def test_multiline_fields_count_each_line_break_once(self):
        cases = (
            ("reason", 300, lambda text: CancelForm({"version": "1", "reason": text})),
            ("note", 1000, lambda text: RoutineForm(
                {"name": "저녁", "at": "16:00", "weekdays": ["1"], "modules": ["meal"],
                 "start_date": str(services.local_date(self.room)), "active": "on", "note": text},
                room=self.room, visible_keys=list(SELECTABLE_MODULES))),
            ("notes", 1000, lambda text: supplies.SupplyForm(
                {"name": "돌봄 물품", "category": "hygiene", "active": "on",
                 "notes": text, "request_token": str(uuid.uuid4())},
                member=self.owner)),
            ("note", 1000, lambda text: PresetForm(
                {"title": "양치", "task": "teeth", "active": "on", "note": text},
                member=self.owner, module="hygiene")),
            ("detail", 300, lambda text: RecordForm(
                record_data("observation", detail=text), room=self.room,
                module="observation", member=self.owner, simple=True)),
        )
        for name, limit, build in cases:
            value = "첫 줄\n".ljust(limit - 1, "가") + "끝"
            submitted = value.replace("\n", "\r\n")
            form = build(submitted)
            with self.subTest(form=type(form).__name__, name=name):
                self.assertTrue(form.is_valid(), form.errors)
                self.assertEqual(form.cleaned_data[name], value)
                self.assertTrue(build(submitted + "밖").has_error(name, "max_length"))

    def test_finishing_timer_keeps_the_recorded_performer(self):
        for module in ("walk", "play", "training"):
            with self.subTest(module=module):
                started = record_actions.perform(self.owner, {
                    "token": str(uuid.uuid4()), "operation": "start", "module": module,
                    "fields": {"performer": str(self.member.pk)},
                })
                activity = Activity.objects.get(pk=started["id"])
                Activity.objects.filter(pk=activity.pk).update(
                    occurred_at=timezone.now() - timedelta(minutes=5),
                )
                record_actions.perform(self.owner, {
                    "token": str(uuid.uuid4()), "operation": "finish", "module": module,
                    "activity_id": str(activity.pk), "version": activity.version,
                })
                activity.refresh_from_db()
                self.assertEqual(activity.performer_id, self.member.pk)
                self.assertEqual(activity.author_id, self.owner.pk)

    def test_stock_permissions_are_checked_again_before_a_cached_form_saves(self):
        form = self.form("inventory", member=self.member, item="공유 품목", unit="g", quantity="100")
        self.assertTrue(form.is_valid(), form.errors)
        Product.objects.create(room=self.room, name="보관 물품", category="medicine",
                               stock_item="공유 품목", stock_unit="g")
        before = Activity.objects.count()
        with self.assertRaises(PermissionDenied):
            services.save_activity(self.member, "inventory", form)
        self.assertEqual(Activity.objects.count(), before)

    def test_food_form_cannot_use_a_product_reclassified_after_validation(self):
        form = self.form("meal", product=str(self.product.pk))
        self.assertTrue(form.is_valid(), form.errors)
        Product.objects.filter(pk=self.product.pk).update(category="medicine")
        with self.assertRaises(ValidationError):
            services.save_activity(self.owner, "meal", form)
        self.assertFalse(Activity.objects.filter(module="meal").exists())

    def test_completed_stock_with_clock_skew_cannot_overdraw_later(self):
        now = timezone.now()
        self.make("inventory", item="재고", unit="g", movement="in", quantity="100",
                  occurred_at=(now-timedelta(minutes=1)).isoformat())
        form = self.form("inventory", item="재고", unit="g", movement="out", quantity="120",
                         occurred_at=(now+timedelta(seconds=30)).isoformat())
        self.assertTrue(form.is_valid(), form.errors)
        with self.assertRaises(ValidationError):
            services.save_activity(self.owner, "inventory", form)
        self.assertEqual(Activity.objects.filter(module="inventory").count(), 1)

    def test_stale_preset_product_is_revalidated_before_it_can_become_a_default(self):
        form = PresetForm({"title": "아침", "product": str(self.product.pk),
                           "quantity": "50", "unit": "g", "active": "on", "is_default": "on"},
                          member=self.owner, module="meal")
        self.assertTrue(form.is_valid(), form.errors)
        Product.objects.filter(pk=self.product.pk).update(active=False)
        with self.assertRaises(ValidationError):
            save_preset(self.owner, "meal", form)
        self.assertFalse(self.room.record_presets.exists())

    def test_product_use_after_form_validation_prevents_reclassification(self):
        form = supplies.SupplyForm({"name": "변경한 물품", "category": "medicine",
            "active": "on", "version": self.product.version, "request_token": str(uuid.uuid4())},
            member=self.owner, instance=self.product)
        self.assertTrue(form.is_valid(), form.errors)
        self.make("meal", product=str(self.product.pk))
        with self.assertRaises(ValidationError):
            services.save_product(self.owner, form, self.product.pk)
        self.product.refresh_from_db()
        self.assertEqual(self.product.category, "meal")

    def test_unsupported_record_dates_return_validation_errors_for_all_modules(self):
        for module in SELECTABLE_MODULES:
            for day in ("0001-01-01T00:00", "9999-12-31T23:59"):
                with self.subTest(module=module, day=day):
                    response = self.client.post(reverse("record_entry", args=[self.room.pk, module]),
                        record_data(module, occurred_at=day), HTTP_X_TAILY_DIALOG="1")
                    self.assertEqual(response.status_code, 422)
        self.assertFalse(Activity.objects.exists())

    def test_supply_form_reads_one_catalogue_but_validates_live_products(self):
        product = Product.objects.create(room=self.room, name="위생용품", category="hygiene",
                                         stock_item="위생용품", stock_unit="piece")
        with CaptureQueriesContext(connection) as queries:
            form = RecordForm(room=self.room, module="hygiene", member=self.owner,
                              initial={"product": str(product.pk)}, simple=True)
            rendered = str(form["product"])
        reads = [q for q in queries if 'FROM "care_product"' in q["sql"]]
        self.assertEqual(len(reads), 1)
        self.assertIn("위생용품", rendered)
        self.assertEqual(form.initial["used_unit"], "piece")
        Product.objects.filter(pk=product.pk).update(active=False)
        with self.assertRaises(ValidationError):
            form.fields["product"].clean(str(product.pk))

    def test_guest_login_preserves_a_lost_response_receipt(self):
        payload = {"token": str(uuid.uuid4()), "operation": "quick", "module": "water"}
        result = record_actions.perform(self.guest, payload)
        services.merge_guest_memberships(self.guest_key, self.member_user)
        replay = record_actions.perform(self.member, payload)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["id"], result["id"])
        self.assertEqual(Activity.objects.filter(module="water").count(), 1)

    def test_stock_created_after_supply_validation_preserves_its_unit(self):
        self.product.stock_item, self.product.stock_unit = "입고 품목", "g"
        self.product.save()
        form = supplies.SupplyForm({"name": self.product.name, "category": "meal", "active": "on",
            "track_stock": "on", "stock_item": "입고 품목", "stock_unit": "piece",
            "version": self.product.version, "request_token": str(uuid.uuid4())},
            member=self.owner, instance=self.product)
        self.assertTrue(form.is_valid(), form.errors)
        self.make("inventory", item="입고 품목", unit="g", movement="in", quantity="100")
        with self.assertRaises(ValidationError):
            supplies.save_supply(self.owner, form, self.product)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_unit, "g")

    def test_stock_privacy_collision_is_checked_under_the_save_lock(self):
        form = supplies.SupplyForm({"name": "공용 물품", "category": "hygiene", "active": "on",
            "track_stock": "on", "stock_item": "같은 재고", "stock_unit": "piece",
            "request_token": str(uuid.uuid4())}, member=self.owner)
        self.assertTrue(form.is_valid(), form.errors)
        Product.objects.create(room=self.room, name="개별 관리 물품", category="medicine",
                               stock_item="같은 재고", stock_unit="piece")
        with self.assertRaises(ValidationError):
            supplies.save_supply(self.owner, form)
        self.assertFalse(Product.objects.filter(room=self.room, name="공용 물품").exists())

    def test_food_history_stays_editable_after_its_food_category_changes(self):
        record = self.make("meal", product=str(self.product.pk))
        nutrition = record.nutrition.copy()
        Product.objects.filter(pk=self.product.pk).update(category="treat", active=False, energy=1)
        form = self.form("meal", instance=record, product=str(self.product.pk), note="기존 기록 메모 수정")
        self.assertTrue(form.is_valid(), form.errors)
        services.save_activity(self.owner, "meal", form, record.pk)
        record.refresh_from_db()
        self.assertEqual(record.nutrition, nutrition)
        self.assertEqual(record.note, "기존 기록 메모 수정")
        self.assertFalse(self.form("meal", product=str(self.product.pk)).is_valid())


class ConcurrentMembershipQualityTests(TransactionTestCase):
    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("Requires independent PostgreSQL connections.")
        users = get_user_model()
        self.user = users.objects.create_user(username="quality_owner")
        self.joiner = users.objects.create_user(username="quality_joiner")
        form = RoomForm({"name": "검수 공간", "species": "dog", "timezone": "Asia/Seoul"})
        self.assertTrue(form.is_valid(), form.errors)
        self.room = services.create_room(self.user, form)
        self.owner = self.room.members.get(role="owner")

    def concurrent_room_write(self, worker, write):
        """Wait for a real database lock, then mutate its related row."""
        process_ids = Queue()

        def run():
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout = '5s'")
                    cursor.execute("SELECT pg_backend_pid()")
                    process_ids.put(cursor.fetchone()[0])
                return worker()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as executor:
            with transaction.atomic():
                Room.objects.select_for_update().get(pk=self.room.pk)
                future = executor.submit(run)
                process_id = process_ids.get(timeout=5)
                deadline = time.monotonic() + 4
                while True:
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT pg_stat_clear_snapshot()")
                        cursor.execute("SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s", [process_id])
                        row = cursor.fetchone()
                    if row and row[0] == "Lock":
                        break
                    self.assertLess(time.monotonic(), deadline, "Second connection never waited for the room lock.")
                    time.sleep(0.01)
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '2s'")
                write()
            return future.result(timeout=10)

    def test_join_and_invitation_revocation_use_the_same_lock_order(self):
        invite, token = services.create_invitation(self.owner, 24, 10)

        def join():
            try:
                services.join_room(SimpleNamespace(user=self.joiner), token, "참여자")
            except ValidationError:
                return "unavailable"
            return "joined"

        result = self.concurrent_room_write(join, lambda: services.revoke_invitation(self.owner, invite.pk))
        self.assertEqual(result, "unavailable")
        self.assertFalse(Membership.objects.filter(room=self.room, user=self.joiner).exists())

    def test_guest_link_and_removal_use_the_same_lock_order(self):
        guest_key = uuid.uuid4()
        guest = Membership.objects.create(room=self.room, guest_key=guest_key, role="guest", display_name="참여자")
        self.concurrent_room_write(
            lambda: services.merge_guest_memberships(guest_key, self.joiner),
            lambda: services.change_member(self.owner, guest.pk, "remove"),
        )
        guest.refresh_from_db()
        self.assertFalse(guest.active)
        self.assertEqual(guest.role, "guest")
