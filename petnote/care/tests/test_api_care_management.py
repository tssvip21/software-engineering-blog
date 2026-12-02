"""The replacement UI completes care through public JSON routes."""
import uuid
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.urls import reverse
from django.utils import timezone

from care import services
from care.models import (
    Activity,
    AutomaticOccurrence,
    Product,
    RecordPreset,
    Routine,
    RoutineRun,
)
from care.services import automation, schedule

from .test_functional import CareCase


def token():
    return str(uuid.uuid4())


class CareManagementApiTests(CareCase):
    def url(self, name, *args):
        return reverse("api_v1:" + name, args=[self.room.pk, *args])

    def post(self, name, body, *args, status=200, member=None):
        client = self.client_for(member) if member else self.client
        response = client.post(self.url(name, *args), body, content_type="application/json")
        self.assertEqual(response.status_code, status, response.content[:1500])
        return response.json().get("data", response.json().get("error"))

    def get(self, name, *args, params=None, member=None, status=200):
        client = self.client_for(member) if member else self.client
        response = client.get(self.url(name, *args), params or {})
        self.assertEqual(response.status_code, status, response.content[:1500])
        return response.json().get("data", response.json().get("error"))

    def defaults(self, data):
        return {f["name"]: f["initial"] for f in data["form"]["fields"] if f["initial"] is not None}

    def routine_payload(self, **changes):
        return {**self.defaults(self.get("routine-form")), "name":"아침 돌봄", "modules":["water", "hygiene"],
                "weekdays":[0, 1, 2, 3, 4, 5, 6], "active":True, "at":"08:00", **changes}

    def test_routine_requests_bound_to_target_version_and_current_manager(self):
        data = self.routine_payload(module_order=["hygiene", "water"])
        result = self.post("routines", data, status=201)
        self.assertTrue(self.post("routines", data)["replayed"])
        self.assertEqual(self.post("routines", {**data, "at":"09:00"}, status=409)["code"], "conflict")
        detail = self.get("routine-detail", result["id"])
        self.assertEqual([i["module"] for i in detail["item"]["items"]], ["hygiene", "water"])
        edit = {**self.defaults(detail), "name":"새 이름"}
        edited = self.post("routine-detail", edit, result["id"])
        self.assertEqual(edited["version"], 2)
        self.assertTrue(self.post("routine-detail", edit, result["id"])["replayed"])
        self.post("routine-detail", {**edit, "request_token":token()}, result["id"], status=409)
        other = self.routine()
        self.post("routine-detail", edit, other.pk, status=409)
        self.post("routine-detail", edit, result["id"], member=self.guest, status=403)
        self.assertIn("modules", self.post("routines", self.routine_payload(modules=["water", "water"]), status=422)["fields"])
        self.assertEqual(Routine.objects.filter(room=self.room, name="새 이름").count(), 1)

    def test_schedule_skip_completion_lost_response_and_cancel(self):
        item = self.routine(("water",)).items.get()
        day = services.local_date(self.room).isoformat()
        skip = {"date":day, "request_token":token(), "note":"외출"}
        self.post("routine-skip", skip, item.pk)
        self.assertTrue(self.post("routine-skip", skip, item.pk)["replayed"])
        self.assertTrue(self.get("routine-schedule", params={"date":day})["items"][0]["skipped"])
        request = {**self.defaults(self.get("routine-complete", item.pk, params={"date":day})), "date":day, "kind":"replace"}
        saved = self.post("routine-complete", request, item.pk, status=201)
        self.assertTrue(self.post("routine-complete", request, item.pk)["replayed"])
        row = self.get("routine-schedule", params={"date":day})["items"][0]
        self.assertTrue(row["done"])
        self.assertEqual(row["activity_id"], saved["id"])
        record = Activity.objects.get(pk=saved["id"])
        services.cancel_activity(self.owner, record.pk, record.version, "착오")
        self.post("routine-complete", request, item.pk, status=409)
        self.assertFalse(self.get("routine-schedule", params={"date":day})["items"][0]["done"])

    def test_link_candidates_hide_private_records_and_reject_other_slots(self):
        item = self.routine(("inventory",)).items.get()
        self.room.guest_sensitive = False
        self.room.save(update_fields=["guest_sensitive"])
        self.make("inventory", member=self.member, item="공개 물품", movement="in", quantity="4", unit="piece", minimum="1")
        private = self.make("inventory", member=self.member, item="숨긴 물품", movement="in", quantity="4", unit="piece", minimum="1")
        Product.objects.create(room=self.room, name="숨긴 약", category="medicine", stock_item="숨긴 물품", stock_unit="piece")
        day = services.local_date(self.room).isoformat()
        rows = self.get("routine-link", item.pk, member=self.member, params={"date":day})["items"]
        self.assertEqual(len(rows), 1)
        self.assertNotEqual(rows[0]["id"], str(private.pk))
        req = {"date":day, "activity_id":rows[0]["id"]}
        self.assertEqual(self.post("routine-link", req, item.pk, member=self.member)["activity_id"], rows[0]["id"])
        self.assertEqual(self.post("routine-link", req, item.pk, member=self.member)["activity_id"], rows[0]["id"])
        other = self.routine(("inventory",)).items.get()
        self.post("routine-link", {"date":day, "activity_id":str(private.pk)}, other.pk, member=self.member, status=403)
        self.assertEqual(RoutineRun.objects.filter(activity_id=rows[0]["id"]).count(), 1)
        self.assertEqual(self.get("routine-link", other.pk, member=self.member, params={"date":day})["items"], [])

    def test_cadence_counts_confirmed_only_and_supports_snooze_retry(self):
        day = services.local_date(self.room)
        payload = {**self.defaults(self.get("cadence-form")), "activity":"water:kind:replace", "interval":2,
                   "unit":"days", "first_due":day.isoformat(), "title":"물 교체"}
        result = self.post("cadences", payload, status=201)
        self.assertTrue(self.post("cadences", payload)["replayed"])
        water = self.make("water", kind="replace", occurred_at=timezone.now().isoformat())
        water.payload["_provenance"] = {"source":"automatic"}
        water.save(update_fields=["payload"])
        self.assertIsNone(self.get("cadences")["items"][0]["last_record_id"])
        snooze = {"request_token":token(), "version":1, "until":(day+timedelta(days=1)).isoformat()}
        self.post("cadence-snooze", snooze, result["id"])
        self.assertTrue(self.post("cadence-snooze", snooze, result["id"])["replayed"])
        self.assertTrue(self.get("cadences")["items"][0]["snoozed"])
        water.payload["_provenance"] = {"source":"confirmed", "confirmed_at":timezone.now().isoformat()}
        water.save(update_fields=["payload"])
        row = self.get("cadences")["items"][0]
        self.assertEqual(row["last_record_id"], str(water.pk))
        self.assertFalse(row["snoozed"])

    def test_supplies_stock_and_presets_round_trip(self):
        data = {**self.defaults(self.get("supply-form")), "category":"hygiene", "name":"칫솔",
                "track_stock":True, "stock_item":"칫솔", "stock_unit":"piece", "active":True}
        result = self.post("supplies", data, status=201)
        self.assertTrue(self.post("supplies", data)["replayed"])
        self.post("supply-detail", data, result["id"], status=409)
        edit = self.defaults(self.get("supply-detail", result["id"]))
        self.post("supply-detail", {**edit,"name":"새 칫솔"}, result["id"])
        self.make("inventory", item="칫솔", movement="in", quantity="4", unit="piece", minimum="1")
        self.assertEqual(self.get("stock-names", params={"q":"칫"})["items"], ["칫솔"])
        self.get("stock-names", member=self.guest, status=403)
        stock = self.get("stock")["items"][0]
        self.assertEqual(float(stock["balance"]), 4)
        self.assertEqual(len(stock["recent_events"]), 1)
        self.assertEqual(self.get("supplies", params={"q":"새 칫솔"})["items"][0]["stock"]["id"], stock["id"])
        self.post("supplies", data, member=self.member, status=403)
        self.assertIn("water", [m["key"] for m in self.get("preset-modules")["modules"]])
        form = self.defaults(self.get("preset-form", "water"))
        first = self.post("presets", {**form,"title":"기본 물","kind":"replace","is_default":True}, "water", status=201)
        second = self.post("presets", {**form,"request_token":token(),"title":"새 물","kind":"replace","is_default":True}, "water", status=201)
        old = self.get("preset-detail", "water", first["id"])["item"]
        self.assertFalse(old["is_default"])
        self.assertEqual(old["version"], 2)
        self.assertTrue(self.get("preset-detail", "water", second["id"])["item"]["is_default"])

    def test_automatic_bulk_preview_apply_retries_and_confirmation(self):
        now = timezone.localtime()
        preset = RecordPreset.objects.create(room=self.room, module="meal", title="아침", data={"quantity":"10", "unit":"g"})
        routine = self.routine(("meal",))
        item = routine.items.get()
        data = {**self.defaults(self.get("automatic-rule", item.pk)), "enabled":True, "preset":str(preset.pk)}
        rule = self.post("automatic-rule", data, item.pk)
        self.assertTrue(self.post("automatic-rule", data, item.pk)["replayed"])
        self.assertEqual(self.get("automatic-rules")["items"][0]["rule_id"], rule["id"])
        # Explicitly place the configuration before today's scheduled time.
        version = item.automatic_rule.versions.get()
        version.effective_at = now.replace(hour=0,minute=0)
        version.snapshot["schedule"]["at"] = "08:00:00"
        version.save(update_fields=["effective_at", "snapshot"])
        routine.at = now.replace(hour=8).time()
        routine.save(update_fields=["at"])
        snap = routine.versions.first()
        snap.snapshot = services.routine_snapshot(routine)
        snap.save(update_fields=["snapshot"])
        self.assertEqual(automation.catch_up_rule(rule["id"], force=True)["created"], 1)
        occurrence = AutomaticOccurrence.objects.get(rule_id=rule["id"])
        day = occurrence.day.isoformat()
        preview = {**self.defaults(self.get("automatic-preview", rule["id"], params={"field":"quantity"})),
                   "field":"quantity","new_value":"25","start":day,"end":day,"reason":"급여량 정정"}
        result = self.post("automatic-preview", preview, rule["id"])
        self.assertEqual(result["rows"][0]["day"], day)
        self.assertEqual(self.post("automatic-preview", preview, rule["id"])["id"], result["id"])
        apply = {"signed_preview":result["signed_preview"]}
        self.assertEqual(self.post("automatic-apply", apply), self.post("automatic-apply", apply))
        self.assertEqual(Activity.objects.get(pk=occurrence.activity_id).payload["quantity"], "25")
        self.room.timezone = "America/Los_Angeles"
        self.room.save(update_fields=["timezone"])
        details = self.get("automatic-confirm", occurrence.pk)
        self.assertEqual(details["timezone"], "Asia/Seoul")
        actual = now.replace(hour=9, microsecond=0)
        confirm = {**self.defaults(details), "actual_at":actual.replace(tzinfo=None).isoformat()}
        self.post("automatic-confirm", confirm, occurrence.pk)
        self.assertEqual(Activity.objects.get(pk=occurrence.activity_id).occurred_at, actual)
        self.post("automatic-confirm", confirm, occurrence.pk)
        self.post("automatic-confirm", {**confirm,"actual_at":now.replace(hour=10).isoformat()}, occurrence.pk, status=409)
        self.get("automatic-rules", member=self.guest, status=403)
        self.post("automatic-apply", apply, member=self.guest, status=403)


    def test_repeat_after_pausing_does_not_claim_the_user_performed_another_activity(self):
        day = services.local_date(self.room).isoformat()
        routine = self.routine(("water", "hygiene"))
        water = routine.items.get(module="water")
        hygiene = routine.items.get(module="hygiene")
        request = {**self.defaults(self.get("routine-complete", water.pk, member=self.member, params={"date":day})),
                   "date":day, "kind":"replace"}
        result = self.post("routine-complete", request, water.pk, member=self.member, status=201)
        record = self.make("hygiene", member=self.member, task="teeth")
        link = {"date":day, "activity_id":str(record.pk)}
        self.post("routine-link", link, hygiene.pk, member=self.member)
        edit = self.defaults(self.get("routine-detail", routine.pk))
        self.post("routine-detail", {**edit,"active":False}, routine.pk)
        self.assertEqual(self.get("routine-schedule")["items"], [])
        self.assertTrue(self.post("routine-complete", request, water.pk, member=self.member)["replayed"])
        self.assertEqual(self.post("routine-link", link, hygiene.pk, member=self.member)["activity_id"], str(record.pk))
        self.assertEqual(Activity.objects.filter(pk=result["id"]).count(), 1)
        self.assertEqual(RoutineRun.objects.filter(item__routine=routine).count(), 2)

    def test_shrinking_inventory_permissions_block_completed_receipt_and_schedule(self):
        day = services.local_date(self.room).isoformat()
        self.room.guest_sensitive = True
        self.room.save(update_fields=["guest_sensitive"])
        routine = self.routine(("inventory",))
        item = routine.items.get()
        request = {**self.defaults(self.get("routine-complete", item.pk, member=self.member, params={"date":day})),
                   "date":day,"item":"비공개","unit":"g","movement":"in","quantity":"75"}
        result = self.post("routine-complete", request, item.pk, member=self.member, status=201)
        Product.objects.create(room=self.room, name="별도 약", category="medicine", stock_item="비공개", stock_unit="g")
        self.room.guest_sensitive = False
        self.room.save(update_fields=["guest_sensitive"])
        self.post("routine-complete", request, item.pk, member=self.member, status=403)
        day_result = self.get("routine-schedule", member=self.member)
        self.assertNotIn(result["id"], str(day_result))
        self.assertFalse(day_result["items"][0]["done"])

    def test_routine_shared_placeholder_name_does_not_expose_its_private_note(self):
        self.room.guest_sensitive = False
        self.room.save(update_fields=["guest_sensitive"])
        payload = self.routine_payload(name="공유된 루틴 활동", note="비공개 메모", modules=["sleep","medication"])
        created = self.post("routines", payload, status=201)
        row = self.get("routine-detail", created["id"], member=self.member)["item"]
        self.assertEqual(row["note"], "")
        form = self.get("routine-complete", row["items"][0]["id"], params={"date":services.local_date(self.room).isoformat()}, member=self.member)
        self.assertNotIn("비공개 메모", str(form))

    def test_nonexistent_and_duplicated_local_schedule_times(self):
        zone = ZoneInfo("America/New_York")
        self.room.timezone = str(zone)
        self.room.save(update_fields=["timezone"])
        owner = services.read_member(self.owner)
        spring, fall = date(2024, 3, 10), date(2024, 11, 3)
        routine = self.routine(("water",))
        routine.at, routine.start_date = time(2, 30), spring
        routine.save()
        routine.versions.create(effective_on=spring, snapshot=services.routine_snapshot(routine))
        routine.at = time(1, 30)
        routine.save()
        routine.versions.create(effective_on=fall, snapshot=services.routine_snapshot(routine))
        now = datetime(2024, 11, 4, 12, tzinfo=zone)
        self.assertEqual(schedule.opportunities(owner, spring, spring, now=now), [])
        result = schedule.opportunities(owner, fall, fall, now=now)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["at"].isoformat(), "2024-11-03T01:30:00-04:00")

    def test_catalogue_pagination_excludes_private_supplies_before_paging(self):
        self.room.guest_sensitive = False
        self.room.save(update_fields=["guest_sensitive"])
        for index, kind in enumerate(("medicine","meal","medicine","meal","meal")):
            Product.objects.create(room=self.room, name=f"목록 {index}", category=kind)
        seen = []
        for page in (1,2):
            result = self.get("supplies", member=self.guest, params={"q":"목록","limit":2,"page":page})
            seen.extend(p["name"] for p in result["items"])
        self.assertEqual(seen, ["목록 1","목록 3","목록 4"])
        self.assertIsNone(result["next_page"])
        self.get("supplies", params={"limit":0}, status=400)

    def test_legacy_wrong_stock_quantity_is_identified_for_repair(self):
        self.make("inventory", item="사료", unit="g", movement="in", quantity="100")
        bad = Activity.objects.create(room=self.room, author=self.owner, module="meal", occurred_at=timezone.now(),
           payload={"_stock":{"item":"사료","unit":"g","quantity":"문자열"}})
        data = self.get("stock")
        self.assertEqual([i["id"] for i in data["issues"]], [str(bad.pk)])
        self.assertEqual(float(data["items"][0]["balance"]), 100)


    def test_stale_removed_or_foreign_preset_is_absent_from_edit_and_schedule(self):
        routine = self.routine(("water", "meal"))
        previous = RecordPreset.objects.create(room=self.room, module="water", title="옛 설정")
        routine.items.filter(module="water").update(active=False, preset=previous)
        foreign = RecordPreset.objects.create(room=self.other_room, module="meal", title="다른 공간 정보")
        routine.items.filter(module="meal").update(preset=foreign)
        version = routine.versions.first()
        version.snapshot = services.routine_snapshot(routine)
        version.save(update_fields=["snapshot"])
        initial = self.defaults(self.get("routine-detail", routine.pk))
        self.assertNotIn(initial.get("preset"), (str(previous.pk), str(foreign.pk)))
        day = services.local_date(self.room)
        entries = schedule.opportunities(self.owner, day, day)
        self.assertEqual(len(entries), 1)
        self.assertIsNone(entries[0]["preset_id"])
