import csv
import io
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, close_old_connections, connection, connections
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from care import services
from care.forms import RoomForm
from care.inventory.ledger import ledger, records_for
from care.models import Activity, AutomaticOccurrence, Membership, Product, Room, RoutineRun
from care.portability import archive
from care.portability.recovery import recover
from care.services import accounts
from .test_functional import CareCase


def upload(raw):
    return SimpleUploadedFile("backup.json", raw, content_type="application/json")


class PortabilityTests(CareCase):
    def test_csv_guards_normalized_formula_prefixes(self):
        from care.portability.csv_export import safe_cell
        for prefix in ("=", " +", "\ufeff@", "＝", "\x00-"):
            self.assertTrue(safe_cell(prefix + "1").startswith("'"))
        self.assertEqual(safe_cell("실측 0"), "실측 0")

    def csv_url(self):
        return reverse("data_csv", args=[self.room.pk])

    def period(self):
        day = services.local_date(self.room)
        return {"start": day - timedelta(days=6), "end": day}

    def test_csv_round_trip_preserves_text_and_source_and_filters_private_records(self):
        self.make("water", note='=1+2, "눈"\n둘째 줄')
        self.make("medication", note="제외할 돌봄")
        other = self.make("meal", note="취소 흔적")
        services.cancel_activity(self.owner, other.pk, other.version, "시험용 취소")
        product = Product.objects.create(room=self.room, name="숨긴 물품", category="medicine", stock_item="비공개 재고", stock_unit="g")
        self.make("inventory", movement="in", item=product.stock_item, quantity="5", unit="g")
        client = self.client_for(self.member)
        response = client.get(self.csv_url(), self.period())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content[:3], b"\xef\xbb\xbf")
        self.assertIn("private", response["Cache-Control"])
        text = response.content.decode("utf-8-sig")
        rows = list(csv.DictReader(io.StringIO(text)))
        self.assertNotIn("제외할 돌봄", text)
        self.assertNotIn("비공개 재고", text)
        self.assertIn('\'=1+2, "눈"\n둘째 줄', [row["메모"] for row in rows])
        self.assertEqual(next(row for row in rows if row["메모"] == "취소 흔적")["취소 여부"], "취소")
        self.assertEqual(client.get(self.csv_url(), {**self.period(), "module": "medication"}).status_code, 403)
        self.member.active = False
        self.member.save()
        self.assertEqual(client.get(self.csv_url(), self.period()).status_code, 404)

    def test_backup_relationships_precise_times_privacy_and_replay(self):
        routine = self.routine(("meal",))
        record = self.make("meal", member=self.member, product=str(self.product.pk), quantity="7.12",
                           performer=str(self.admin.pk), note="표시 holder@example.invalid")
        services.link_activity(self.owner, routine.items.get().pk, services.local_date(self.room), record.pk)
        services.cancel_activity(self.owner, record.pk, record.version, "기록 취소")
        record.refresh_from_db()
        payload = self.client.get(reverse("data_backup", args=[self.room.pk]))
        self.assertEqual(payload.status_code, 200)
        self.assertIn("private", payload["Cache-Control"])
        for forbidden in (str(self.member.pk), str(self.owner.pk), str(self.product.pk), str(record.pk),
                          self.member.display_name + '"', "holder@", "client_key", "guest_key", "request_token"):
            self.assertNotIn(forbidden, payload.content.decode())
        restore_url = reverse("data_restore")
        recipient = self.client_for(self.other_room.members.get(role="owner"))
        preview = recipient.post(restore_url, {"step": "preview", "backup": upload(payload.content)})
        self.assertContains(preview, "복원할 내용 확인")
        proof = preview.context["proof"]
        self.assertEqual(Room.objects.count(), 2)
        wrong = self.client.post(restore_url, {"step": "apply", "confirm": "yes", "proof": proof, "backup": upload(payload.content)})
        self.assertEqual(wrong.status_code, 400)
        for _ in range(2):
            response = recipient.post(restore_url, {"step": "apply", "confirm": "yes", "proof": proof, "backup": upload(payload.content)})
            self.assertEqual(response.status_code, 302)
        target = Room.objects.exclude(pk__in=(self.room.pk, self.other_room.pk)).get()
        self.assertEqual(target.owner_id, self.outsider_user.pk)
        self.assertEqual(target.members.filter(active=True).count(), 1)
        copied = target.activities.get()
        self.assertNotEqual(copied.author_id, record.author_id)
        self.assertNotEqual(copied.author_id, copied.performer_id)
        self.assertFalse(copied.author.active)
        self.assertIsNone(copied.author.user_id)
        self.assertEqual(copied.note, "표시 [메일]")
        self.assertEqual(copied.created_at, record.created_at)
        self.assertEqual(copied.occurred_at, record.occurred_at)
        self.assertEqual(copied.payload["product_id"], str(target.products.get().pk))
        self.assertEqual(copied.revisions.count(), record.revisions.count())
        self.assertTrue(copied.voided)
        recover(target.members.get(role="owner"), copied.pk, copied.version)
        self.assertEqual(target.routines.get().items.get().runs.get().activity_id, copied.pk)
        self.assertTrue(Activity.objects.get(pk=record.pk).voided)
        self.assertEqual(Room.objects.count(), 3)

    def test_invalid_upload_rejects_unconfirmed_and_resists_mid_restore_failure(self):
        raw = archive.download(self.owner)
        data, checksum = archive.parse_upload(upload(raw))
        proof = archive.preview_proof(self.owner_user, checksum)
        before = Room.objects.count(), Membership.objects.count()
        for value in (b"[]", b"{}", b"{", b'{"backup":1,"backup":2}', raw.replace(b'"version":1', b'"version":9', 1)):
            with self.subTest(size=len(value)):
                with self.assertRaises(ValidationError):
                    archive.parse_upload(upload(value))
        with patch("care.portability.archive.MAX_BYTES", 100), self.assertRaises(ValidationError):
            archive.parse_upload(upload(raw))
        with patch("care.portability.archive.Import.apply", side_effect=IntegrityError("synthetic failure")):
            response = self.client.post(reverse("data_restore"), {"step": "apply", "confirm": "yes",
                                       "proof": proof, "backup": upload(raw)})
            self.assertEqual(response.status_code, 503)
        self.assertEqual((Room.objects.count(), Membership.objects.count()), before)
        self.assertEqual(self.client.post(reverse("data_restore"), {"step": "apply",
                         "proof": proof, "backup": upload(raw)}).status_code, 400)
        self.assertEqual(self.client_for(self.admin).get(reverse("data_backup", args=[self.room.pk])).status_code, 403)
        self.assertEqual(self.client_for(self.guest).get(self.csv_url(), self.period()).status_code, 403)
        guarded = Client(enforce_csrf_checks=True)
        guarded.force_login(self.owner_user)
        self.assertEqual(guarded.post(reverse("data_restore"), {"step": "preview", "backup": upload(raw)}).status_code, 403)
        with override_settings(PUBLIC_DEMO=True):
            self.assertEqual(self.client.get(reverse("data_restore")).status_code, 403)

    def test_export_rechecks_a_deactivated_account_even_with_a_previous_member(self):
        from care.portability.csv_export import records_csv
        day = services.local_date(self.room)
        get_user_model().objects.filter(pk=self.owner_user.pk).update(is_active=False)
        with self.assertRaises(PermissionDenied):
            archive.download(self.owner)
        with self.assertRaises(PermissionDenied):
            records_csv(self.owner, day, day, "")

    def test_restore_record_rejects_new_slot_and_negative_stock_atomically(self):
        row = self.make("meal")
        item = self.routine(("meal",)).items.get()
        day = services.local_date(self.room)
        services.link_activity(self.owner, item.pk, day, row.pk)
        services.cancel_activity(self.owner, row.pk, row.version, "합성 취소")
        newer = self.make("meal")
        services.link_activity(self.owner, item.pk, day, newer.pk)
        with self.assertRaises(services.Conflict):
            recover(self.owner, row.pk, row.version + 1)
        row.refresh_from_db()
        self.assertTrue(row.voided)
        self.assertEqual(RoutineRun.objects.get(item=item).activity_id, newer.pk)
        self.make("inventory", item="재고", movement="in", quantity="12", unit="g")
        use = self.make("inventory", item="재고", movement="out", quantity="10", unit="g")
        services.cancel_activity(self.owner, use.pk, use.version, "재고 취소")
        self.make("inventory", item="재고", movement="out", quantity="12", unit="g")
        with self.assertRaises(ValidationError):
            recover(self.owner, use.pk, use.version + 1)
        use.refresh_from_db()
        self.assertTrue(use.voided)
        self.assertEqual(use.revisions.count(), 2)

    def test_automatic_snapshot_ledger_and_recovery_round_trip(self):
        from datetime import datetime, time
        from zoneinfo import ZoneInfo
        from care.services import automation
        from care.models import RecordPreset, Routine, RoutineItem
        day = services.local_date(self.room) - timedelta(days=2)
        at = datetime.combine(day, time(7), ZoneInfo(self.room.timezone))
        self.product.stock_item, self.product.stock_unit = "식사 재고", "g"
        self.product.save()
        self.make("inventory", item="식사 재고", movement="in", quantity="80", unit="g",
                  occurred_at=(at-timedelta(hours=1)).isoformat())
        preset = RecordPreset.objects.create(room=self.room, product=self.product, module="meal", title="설정",
                                              data={"quantity": "10", "unit": "g"})
        routine = Routine.objects.create(room=self.room, name="루틴", at=time(8), weekdays=list(range(7)), start_date=day)
        item = RoutineItem.objects.create(routine=routine, module="meal", preset=preset)
        rule = automation.configure_rule(self.owner, item.pk, enabled=True, preset_id=preset.pk, now=at)
        automation.catch_up_rule(rule.pk, now=at + timedelta(hours=3), force=True)
        old = self.room.activities.filter(module="meal").first()
        services.cancel_activity(self.owner, old.pk, old.version, "자동 기록 취소")
        data, hash_ = archive.parse_upload(upload(archive.download(self.owner)))
        target, _ = archive.restore(self.owner_user, data, hash_, archive.preview_proof(self.owner_user, hash_))
        self.assertEqual(target.automatic_rules.filter(enabled=True).count(), 0)
        copied = target.activities.get(voided=True)
        occ = AutomaticOccurrence.objects.get(activity=copied)
        self.assertEqual(copied.payload["_provenance"]["rule_version_id"], str(occ.rule_version_id))
        self.assertEqual(copied.payload["_provenance"]["occurrence_id"], str(occ.pk))
        self.assertEqual(copied.payload["_preset"]["id"], str(target.record_presets.get().pk))
        self.assertEqual(copied.nutrition["snapshot"]["id"], str(target.products.get().pk))
        self.assertEqual(ledger(records_for(self.room))["items"][0]["balance"], ledger(records_for(target))["items"][0]["balance"])
        recover(target.members.get(role="owner"), copied.pk, copied.version)
        occ.refresh_from_db()
        self.assertEqual(occ.state, "generated")
        self.assertEqual(occ.rule.item.runs.get(date=occ.day).activity_id, copied.pk)
        new_rule = target.automatic_rules.get()
        after_pause = at + timedelta(days=6)
        with patch("django.utils.timezone.now", return_value=after_pause):
            automation.configure_rule(target.members.get(role="owner"), new_rule.item_id, enabled=True,
                                      preset_id=target.record_presets.get().pk, expected_version=new_rule.version, now=after_pause)
        automation.catch_up_rule(new_rule.pk, now=after_pause + timedelta(hours=2), force=True)
        self.assertFalse(new_rule.occurrences.filter(day__gt=services.local_date(target), day__lt=after_pause.date()).exists())
        self.assertTrue(new_rule.occurrences.filter(day=after_pause.date()).exists())
        # The source schedule's 08:00 already passed on the day of the import.
        # Opt in just after copying and use another room timezone for future dates.
        same_day, _ = archive.restore(self.admin_user, data, hash_, archive.preview_proof(self.admin_user, hash_))
        same_day.timezone = "America/New_York"
        same_day.save(update_fields=["timezone"])
        actor = same_day.members.get(role="owner")
        rule = same_day.automatic_rules.get()
        self.assertFalse(rule.versions.last().snapshot["enabled"])
        original_count = rule.occurrences.count()
        reenabled = timezone.now() + timedelta(minutes=1)
        automation.configure_rule(actor, rule.item_id, enabled=True, preset_id=same_day.record_presets.get().pk,
                                  expected_version=rule.version, now=reenabled)
        automation.catch_up_rule(rule.pk, now=reenabled, force=True)
        self.assertEqual(rule.occurrences.count(), original_count)
        tomorrow = reenabled.astimezone(ZoneInfo(same_day.timezone)).date() + timedelta(days=1)
        automation.catch_up_rule(rule.pk, now=datetime.combine(tomorrow, time(9), ZoneInfo(same_day.timezone)), force=True)
        self.assertTrue(rule.occurrences.filter(day=tomorrow).exists())



@skipUnless(connection.vendor == "postgresql", "PostgreSQL row-lock semantics")
class PortabilityRaceTests(TransactionTestCase):
    def setUp(self):
        user_model = get_user_model()
        self.originator = user_model.objects.create_user("source-fixture")
        self.recipient = user_model.objects.create_user("recipient-fixture")
        room = services.create_room(self.originator, RoomForm({"name": "합성 공간", "timezone": "Asia/Seoul",
                                                              "species": "dog", "use_defaults": "on"}))
        self.source = room
        self.data, self.checksum = archive.parse_upload(upload(archive.download(room.members.get(role="owner"))))
        self.proof = archive.preview_proof(self.recipient, self.checksum)

    def race(self, *functions):
        barrier = Barrier(len(functions))
        def perform(fn):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                return fn()
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=len(functions)) as pool:
            jobs = [pool.submit(perform, fn) for fn in functions]
            return [job.result(timeout=40) for job in jobs]

    def restore(self):
        try:
            return archive.restore(self.recipient, self.data, self.checksum, self.proof)[1]
        except PermissionDenied:
            return "closed"

    def test_two_confirmations_create_one_room(self):
        self.assertCountEqual(self.race(self.restore, self.restore), [True, False])
        room = Room.objects.get(owner=self.recipient)
        self.assertEqual(room.members.filter(active=True, role="owner").count(), 1)
        self.assertEqual(room.module_settings.count(), self.source.module_settings.count())

    def test_closure_and_import_serialize_on_the_recipient_identity(self):
        def close():
            try:
                accounts.close_account(self.recipient, accounts.impact_signature([]), "계정 탈퇴")
                return "closed"
            except services.Conflict:
                return "owns-room"
        imported, closed = self.race(self.restore, close)
        alive = get_user_model().objects.filter(pk=self.recipient.pk).exists()
        if alive:
            self.assertEqual((imported, closed), (True, "owns-room"))
            self.assertEqual(Room.objects.filter(owner=self.recipient).count(), 1)
        else:
            self.assertEqual((imported, closed), ("closed", "closed"))
            self.assertEqual(Room.objects.count(), 1)
