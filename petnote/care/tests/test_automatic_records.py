"""Automation must retain provenance, preserve manual work and correct stock atomically."""
import io
import uuid
from copy import deepcopy
from datetime import datetime, time, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from care import services
from care.forms import RecordForm
from care.inventory.ledger import ledger, records_for
from care.models import (Activity, AutomaticOccurrence, AutomaticRecordRule, AutomaticRuleVersion,
                         Product, RecordPreset, Room, Routine, RoutineItem, RoutineRun, RoutineVersion)
from care.services import automation
from .test_functional import CareCase


class AutomaticRecordTests(CareCase):
    def setUp(self):
        super().setUp()
        day = services.local_date(self.room)-timedelta(days=2)
        self.origin = datetime.combine(day, time(7), ZoneInfo(self.room.timezone))

    def setup_rule(self, module="meal", data=None, stock=None):
        if stock:
            self.product.stock_item, self.product.stock_unit = "사료 재고", "g"
            self.product.save()
            self.make("inventory", item="사료 재고", movement="in", quantity=str(stock), unit="g",
                      occurred_at=(self.origin-timedelta(hours=1)).isoformat())
        defaults = {"meal": {"quantity": "10", "unit": "g", "food_name": "사료"},
                    "water": {"kind": "replace", "unit": "ml"},
                    "hygiene": {"task": "teeth"},
                    "cleaning": {"target": "bedding", "task": "침구 청소"}}
        preset = RecordPreset.objects.create(room=self.room, module=module, title="고정 설정",
            data=data or defaults.get(module, {}), product=self.product if module=="meal" else None)
        routine = Routine.objects.create(room=self.room, name="아침 돌봄", at=time(8),
            weekdays=list(range(7)), start_date=self.origin.date(), active=True)
        item = RoutineItem.objects.create(routine=routine, module=module, preset=preset)
        rule = automation.configure_rule(self.owner, item.pk, enabled=True, preset_id=preset.pk, now=self.origin)
        return rule, item, preset

    def test_automatic_entry_respects_same_daily_limit(self):
        rule, _, _ = self.setup_rule("water")
        for _ in range(10):
            self.make("water", kind="replace", occurred_at=self.origin.isoformat())
        result = automation.catch_up_rule(rule.pk, now=self.origin + timedelta(hours=2), force=True)
        self.assertEqual(result["errors"], 1)
        self.assertIn("하루 10회", rule.occurrences.get(day=self.origin.date()).error)
        self.assertEqual(Activity.objects.filter(module="water").count(), 10)

    def generate(self, rule):
        return automation.catch_up_rule(rule.pk, force=True)

    def preview(self, rule, **changes):
        options = dict(start=self.origin.date(), end=services.local_date(self.room), changes={"quantity": "20"})
        options.update(changes)
        return automation.preview_bulk(self.owner, rule.pk, **options)

    def change_timezone(self, zone, *, at=None):
        from care.services.profiles import SpacePreferencesForm, save_preferences
        self.owner.refresh_from_db()
        actor = services.read_member(self.owner)
        data = {"timezone": zone, "version": actor.room.settings_version,
                "personal_before": "1" if actor.notices_enabled else "0", "request_token": str(uuid.uuid4())}
        if actor.notices_enabled:
            data["notices_enabled"] = "on"
        if actor.room.guest_sensitive:
            data["guest_sensitive"] = "on"
        form = SpacePreferencesForm(data, member=actor)
        self.assertTrue(form.is_valid(), form.errors)
        if at:
            with patch("django.utils.timezone.now", return_value=at):
                save_preferences(actor, form)
        else:
            save_preferences(actor, form)
        self.room.refresh_from_db()

    def test_opt_in_does_not_backfill_before_authorization_or_infer_consumption(self):
        rule, item, _ = self.setup_rule()
        count = self.generate(rule)["created"]
        self.assertEqual(count, 3)
        rows = list(Activity.objects.filter(automatic_occurrence__rule=rule))
        self.assertTrue(all(a.payload["consumed"] is None for a in rows))
        self.assertTrue(all(a.nutrition["basis"] == "provided" for a in rows))
        self.assertTrue(all(a.payload["_provenance"]["source"] == "automatic" for a in rows))
        self.assertTrue(all(a.payload["_provenance"]["time_basis"] == "scheduled" for a in rows))
        self.assertTrue(all(a.performer_id is None for a in rows))
        self.assertEqual(RoutineRun.objects.filter(item=item).count(), 3)
        self.assertFalse(AutomaticOccurrence.objects.filter(rule=rule, day__lt=self.origin.date()).exists())

    def test_opt_in_after_scheduled_time_starts_at_next_occurrence(self):
        rule, _, _ = self.setup_rule()
        AutomaticRuleVersion.objects.filter(rule=rule).update(effective_at=self.origin.replace(hour=9))
        self.assertEqual(self.generate(rule)["created"], 2)

    def test_measurements_and_drugs_cannot_be_automatically_completed(self):
        for module in ("weight", "medication", "sleep", "toilet", "observation", "shedding", "veterinary"):
            with self.subTest(module=module), self.assertRaises(ValidationError):
                self.setup_rule(module)
        with self.assertRaises(ValidationError):
            self.setup_rule("water", {"kind": "measured", "amount": "50", "unit": "ml"})

    def test_retry_and_cancellation_never_duplicate_or_deduct_twice(self):
        rule, _, _ = self.setup_rule(stock=100)
        self.generate(rule)
        self.assertEqual(self.generate(rule)["created"], 0)
        original = Activity.objects.filter(automatic_occurrence__rule=rule).first()
        services.cancel_activity(self.owner, original.pk, original.version, "수행하지 않음")
        self.assertEqual(self.generate(rule)["created"], 0)
        self.assertEqual(AutomaticOccurrence.objects.filter(rule=rule).count(), 3)
        balance = ledger(records_for(self.room))["items"][0]["balance"]
        self.assertEqual(balance, 80)

    def test_existing_manual_completion_and_skip_are_respected(self):
        rule, item, _ = self.setup_rule()
        day = self.origin.date()
        RoutineRun.objects.create(item=item, date=day, skipped_at=timezone.now(), skip_note="건너뜀")
        manual = self.make("meal", quantity="5", unit="g", occurred_at=(self.origin+timedelta(days=1, hours=1)).isoformat())
        RoutineRun.objects.create(item=item, date=day+timedelta(days=1), activity=manual)
        self.assertEqual(self.generate(rule)["created"], 1)
        self.assertEqual(AutomaticOccurrence.objects.get(rule=rule, day=day).state, "suppressed")
        self.assertEqual(AutomaticOccurrence.objects.get(rule=rule, day=day+timedelta(days=1)).state, "manual")

    def test_snapshots_keep_old_amount_and_product_information(self):
        rule, item, preset = self.setup_rule()
        preset.data["quantity"] = "30"
        preset.version += 1
        preset.save()
        self.product.energy = 450
        self.product.save()
        automation.configure_rule(self.owner, item.pk, enabled=True, preset_id=preset.pk,
                                  expected_version=rule.version, now=self.origin+timedelta(days=1))
        self.generate(rule)
        rows = list(AutomaticOccurrence.objects.filter(rule=rule).select_related("activity").order_by("day"))
        self.assertEqual([x.activity.payload["quantity"] for x in rows], ["10", "30", "30"])
        self.assertEqual([x.activity.nutrition["snapshot"]["energy"] for x in rows], ["380.000", "450.000", "450.000"])

    def test_a_later_promotion_cannot_backfill_a_revoked_managers_schedule(self):
        rule, item, preset = self.setup_rule("water")
        rule = automation.configure_rule(self.admin, item.pk, enabled=True, preset_id=preset.pk,
                                         expected_version=rule.version, now=self.origin + timedelta(minutes=5))
        first = self.origin + timedelta(hours=1)
        self.assertEqual(automation.catch_up_rule(rule.pk, now=first, force=True)["created"], 1)
        due = first + timedelta(days=1)
        with patch.object(timezone, "now", return_value=due - timedelta(minutes=1)):
            services.change_member(self.owner, self.admin.pk, "demote")
        with patch.object(timezone, "now", return_value=due + timedelta(minutes=1)):
            services.change_member(self.owner, self.admin.pk, "promote")

        # Neither a worker nor a browser checked the rule between role changes.
        self.assertEqual(automation.catch_up_rule(rule.pk, now=due + timedelta(minutes=2), force=True)["created"], 0)
        rule.refresh_from_db()
        self.assertFalse(rule.enabled)
        self.assertTrue(rule.last_error)
        automation.configure_rule(self.owner, item.pk, enabled=True, preset_id=preset.pk,
                                  expected_version=rule.version, now=due + timedelta(minutes=3))
        following = due + timedelta(days=1)
        self.assertEqual(automation.catch_up_rule(rule.pk, now=following, force=True)["created"], 1)
        self.assertEqual(list(rule.occurrences.order_by("day").values_list("day", flat=True)),
                         [first.date(), following.date()])

    def test_disabled_rule_and_revoked_manager_cannot_generate(self):
        rule, item, preset = self.setup_rule()
        automation.configure_rule(self.owner, item.pk, enabled=False, expected_version=rule.version)
        self.assertEqual(self.generate(rule)["created"], 0)
        rule.refresh_from_db()
        automation.configure_rule(self.owner, item.pk, enabled=True, preset_id=preset.pk, expected_version=rule.version)
        self.owner.active = False
        self.owner.save()
        self.assertEqual(self.generate(rule)["created"], 0)
        rule.refresh_from_db()
        self.assertTrue(rule.last_error)
        self.assertFalse(rule.enabled)

    def test_worker_without_browser_and_failed_stock_retry(self):
        rule, _, _ = self.setup_rule(stock=20)
        output = io.StringIO()
        call_command("tick_autorecords", room=str(self.room.pk), stdout=output)
        self.assertEqual(AutomaticOccurrence.objects.filter(rule=rule, state="generated").count(), 2)
        self.assertEqual(AutomaticOccurrence.objects.filter(rule=rule, state="failed").count(), 1)
        self.make("inventory", item="사료 재고", movement="in", quantity="100", unit="g",
                  occurred_at=(self.origin-timedelta(minutes=30)).isoformat())
        self.assertEqual(self.generate(rule)["created"], 1)
        self.assertFalse(AutomaticOccurrence.objects.filter(rule=rule, state="failed").exists())

    def test_bulk_preview_is_nonmutating_and_apply_is_idempotent(self):
        rule, _, _ = self.setup_rule(stock=100)
        self.generate(rule)
        batch, token = self.preview(rule)
        self.assertEqual(batch.preview["count"], 3)
        self.assertEqual({a.payload["quantity"] for a in Activity.objects.filter(automatic_occurrence__rule=rule)}, {"10"})
        result = automation.apply_bulk(self.owner, token)
        self.assertEqual(result["count"], 3)
        self.assertEqual(automation.apply_bulk(self.owner, token), result)
        self.assertEqual({a.payload["quantity"] for a in Activity.objects.filter(automatic_occurrence__rule=rule)}, {"20"})
        self.assertEqual(ledger(records_for(self.room))["items"][0]["balance"], 40)
        self.assertEqual(rule.versions.count(), 1)

    def test_negative_stock_rolls_back_entire_batch_including_future(self):
        rule, _, _ = self.setup_rule(stock=100)
        self.generate(rule)
        batch, token = self.preview(rule, changes={"quantity": "40"}, update_future=True)
        with self.assertRaises(ValidationError):
            automation.apply_bulk(self.owner, token)
        self.assertEqual({a.payload["quantity"] for a in Activity.objects.filter(automatic_occurrence__rule=rule)}, {"10"})
        self.assertEqual(rule.versions.count(), 1)
        batch.refresh_from_db()
        self.assertIsNone(batch.applied_at)

    def test_future_update_is_separate_and_does_not_change_shared_preset(self):
        rule, _, preset = self.setup_rule()
        self.generate(rule)
        _, token = self.preview(rule, update_future=True)
        automation.apply_bulk(self.owner, token)
        self.assertEqual(rule.versions.last().snapshot["payload"]["quantity"], "20")
        preset.refresh_from_db()
        self.assertEqual(preset.data["quantity"], "10")

    def test_individual_edit_excluded_by_default_and_preserved_on_bulk(self):
        rule, _, _ = self.setup_rule()
        self.generate(rule)
        original = Activity.objects.filter(automatic_occurrence__rule=rule).first()
        data = {**original.payload, "client_key": str(original.client_key), "version": original.version,
                "status": "done", "occurred_at": original.occurred_at.isoformat(), "quantity": "12",
                "product": str(self.product.pk), "consumed": "8", "confirm_performed": "on"}
        form = RecordForm(data, room=self.room, module="meal", member=self.owner, instance=original, simple=True)
        self.assertTrue(form.is_valid(), form.errors)
        changed, _ = services.save_activity(self.owner, "meal", form, original.pk)
        batch, _ = self.preview(rule)
        self.assertEqual(batch.preview["count"], 2)
        batch, token = self.preview(rule, include_modified=True)
        self.assertEqual(batch.preview["count"], 3)
        automation.apply_bulk(self.owner, token)
        changed.refresh_from_db()
        self.assertEqual(changed.payload["consumed"], "8")
        self.assertTrue(changed.automatic_occurrence.individually_edited)

    def test_stale_and_tampered_previews_fail(self):
        rule, _, _ = self.setup_rule()
        self.generate(rule)
        _, token = self.preview(rule)
        with self.assertRaises(ValidationError):
            automation.apply_bulk(self.owner, token+"x")
        self.make("water", kind="replace", unit="ml")
        with self.assertRaises(services.Conflict):
            automation.apply_bulk(self.owner, token)

    def test_other_member_and_other_room_cannot_apply_preview(self):
        rule, _, _ = self.setup_rule()
        self.generate(rule)
        _, token = self.preview(rule)
        with self.assertRaises(PermissionDenied):
            automation.apply_bulk(self.member, token)
        outsider = self.other_room.members.get(role="owner")
        with self.assertRaises(PermissionDenied):
            automation.apply_bulk(outsider, token)

    def test_confirmation_keeps_consumption_unknown_and_actual_time_explicit(self):
        rule, _, _ = self.setup_rule()
        self.generate(rule)
        occurrence = rule.occurrences.select_related("activity").first()
        actual = occurrence.due_at+timedelta(minutes=12)
        activity = automation.confirm_occurrence(self.owner, occurrence.pk,
            expected_version=occurrence.activity.version, actual_at=actual)
        self.assertEqual(activity.occurred_at, actual)
        self.assertEqual(activity.payload["_provenance"]["source"], "confirmed")
        self.assertEqual(activity.payload["_provenance"]["time_basis"], "actual")
        self.assertIsNone(activity.payload["consumed"])
        self.assertEqual(activity.performer_id, self.owner.pk)

    def test_water_bulk_cannot_turn_replenishment_into_measurement(self):
        rule, _, _ = self.setup_rule("water")
        self.generate(rule)
        with self.assertRaises(ValidationError):
            self.preview(rule, changes={"kind": "measured", "amount": "100"})

    def test_bulk_respects_completed_observation_values(self):
        rule, _, _ = self.setup_rule()
        self.generate(rule)
        a = Activity.objects.filter(automatic_occurrence__rule=rule).first()
        payload = deepcopy(a.payload)
        payload["consumed"] = "9"
        Activity.objects.filter(pk=a.pk).update(payload=payload, version=2)
        with self.assertRaises(ValidationError):
            self.preview(rule, changes={"quantity": "5"}, include_modified=True)

    def test_room_deletion_cascades_automation_and_preview(self):
        rule, _, _ = self.setup_rule()
        self.generate(rule)
        self.preview(rule)
        services.delete_room(self.owner, self.room.name+" 삭제")
        self.assertFalse(Room.objects.filter(pk=self.room.pk).exists())
        self.assertFalse(AutomaticRecordRule.objects.filter(pk=rule.pk).exists())

    def test_bulk_product_change_freezes_the_new_product_and_moves_stock_once(self):
        rule, _, _ = self.setup_rule(stock=100)
        new_product = Product.objects.create(room=self.room, name="새 사료", energy=400, energy_basis="100g",
                                            stock_item="새 사료 재고", stock_unit="g")
        self.make("inventory", item="새 사료 재고", movement="in", quantity="100", unit="g",
                  occurred_at=(self.origin-timedelta(hours=1)).isoformat())
        self.generate(rule)
        _, token = self.preview(rule, changes={"product": str(new_product.pk)})
        automation.apply_bulk(self.owner, token)
        balances = {x["name"]: x["balance"] for x in ledger(records_for(self.room))["items"]}
        self.assertEqual(balances, {"사료 재고": 100, "새 사료 재고": 70})
        activities = Activity.objects.filter(automatic_occurrence__rule=rule)
        self.assertTrue(all(a.nutrition["kcal"] == "40.000" for a in activities))
        self.assertTrue(all(a.nutrition["snapshot"]["name"] == "새 사료" for a in activities))

    def test_schedule_change_and_inactivation_keep_historical_schedule(self):
        rule, item, _ = self.setup_rule()
        item.routine.at = time(10)
        item.routine.version += 1
        item.routine.save()
        automation.sync_routine_automation(item.routine, self.owner, now=self.origin+timedelta(days=1))
        item.routine.active = False
        item.routine.version += 1
        item.routine.save()
        automation.sync_routine_automation(item.routine, self.owner, now=self.origin+timedelta(days=2))
        self.generate(rule)
        occurrences = list(rule.occurrences.order_by("day"))
        self.assertEqual(len(occurrences), 2)
        self.assertEqual([timezone.localtime(x.due_at).hour for x in occurrences], [8, 10])

    def test_preset_edit_keeps_old_values_and_updates_future_versions(self):
        rule, _, preset = self.setup_rule()
        preset.data["quantity"] = "25"
        preset.version += 1
        preset.save()
        automation.sync_preset_automation(preset, self.owner, now=self.origin+timedelta(days=1))
        self.generate(rule)
        self.assertEqual([o.activity.payload["quantity"] for o in rule.occurrences.order_by("day")], ["10", "25", "25"])

    def test_settings_and_bulk_http_flow(self):
        rule, item, _ = self.setup_rule()
        self.generate(rule)
        for name, args in (("automation_settings", [self.room.pk]), ("automation_edit", [self.room.pk, item.pk]),
                           ("automation_bulk", [self.room.pk, rule.pk])):
            response = self.client.get(reverse(name, args=args))
            self.assertEqual(response.status_code, 200, response.content[:1500])
        response = self.client.post(reverse("automation_bulk", args=[self.room.pk, rule.pk]), {
            "field": "quantity", "new_value": "20", "start": self.origin.date().isoformat(),
            "end": services.local_date(self.room).isoformat(), "reason": "제공량 정정", "request_token": str(uuid.uuid4())})
        self.assertEqual(response.status_code, 200, response.content[:1500])
        self.assertContains(response, "3건 수정")
        self.assertContains(response, "급여량: 10")
        token = response.context["signed_preview"]
        applied = self.client.post(reverse("automation_apply", args=[self.room.pk]), {"signed_preview": token})
        self.assertEqual(applied.status_code, 302, applied.content[:1500])
        self.assertEqual({o.activity.payload["quantity"] for o in rule.occurrences.all()}, {"20"})

    def test_confirm_http_flow_and_repeat_do_not_duplicate(self):
        rule, _, _ = self.setup_rule()
        self.generate(rule)
        occurrence = rule.occurrences.first()
        url = reverse("automation_confirm", args=[self.room.pk, occurrence.pk])
        self.assertEqual(self.client.get(url).status_code, 200)
        data = {"version": occurrence.activity.version, "actual_at": timezone.localtime(occurrence.due_at).strftime("%Y-%m-%dT%H:%M")}
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302, response.content[:1500])
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(AutomaticOccurrence.objects.filter(rule=rule).count(), 3)
        self.assertEqual(Activity.objects.filter(automatic_occurrence__rule=rule).count(), 3)

    def test_product_information_changes_only_future_record_versions(self):
        rule, _, _ = self.setup_rule()
        self.product.energy = 450
        self.product.version += 1
        self.product.save()
        automation.sync_product_automation(self.product, self.owner, now=self.origin+timedelta(days=1))
        self.generate(rule)
        self.assertEqual([o.activity.nutrition["kcal"] for o in rule.occurrences.order_by("day")], ["38.000", "45.000", "45.000"])

    def test_unconfirmed_water_edit_cannot_store_a_measurement_as_automatic(self):
        rule, _, _ = self.setup_rule("water")
        self.generate(rule)
        original = rule.occurrences.first().activity
        data = {**original.payload, "client_key": str(original.client_key), "version": original.version,
                "status": "done", "occurred_at": original.occurred_at.isoformat(),
                "kind": "measured", "amount": "75"}
        form = RecordForm(data, room=self.room, module="water", member=self.owner, instance=original, simple=True)
        self.assertFalse(form.is_valid())
        self.assertIn("kind", form.errors)
        data["confirm_performed"] = "on"
        form = RecordForm(data, room=self.room, module="water", member=self.owner, instance=original, simple=True)
        self.assertFalse(form.is_valid())
        self.assertIn("kind", form.errors)
        original.refresh_from_db()
        self.assertNotEqual(original.payload["kind"], "measured")

    def test_automatic_schedule_is_unconfirmed_and_links_to_confirmation(self):
        from care.services.schedule import completion_summary
        rule, item, _ = self.setup_rule()
        RoutineVersion.objects.create(routine=item.routine, effective_on=self.origin.date(),
                                      snapshot=services.routine_snapshot(item.routine))
        self.generate(rule)
        summary = completion_summary(self.owner, self.origin.date(), services.local_date(self.room))
        self.assertEqual((summary["planned"], summary["done"], summary["automatic"], summary["unrecorded"]), (3, 0, 3, 0))
        for row in summary["rows"]:
            self.assertFalse(row["done"])
            self.assertTrue(row["automatic"])
            self.assertEqual(row["state"], "자동 기록 · 확인 전")
            occurrence = rule.occurrences.get(day=row["date"])
            self.assertEqual(row["confirm_url"], reverse("automation_confirm", args=[self.room.pk, occurrence.pk]))
        guest_rows = completion_summary(self.member, self.origin.date(), services.local_date(self.room))["rows"]
        self.assertTrue(all(row["confirm_url"] is None for row in guest_rows))
        occurrence = rule.occurrences.first()
        automation.confirm_occurrence(self.owner, occurrence.pk, expected_version=occurrence.activity.version,
                                      actual_at=occurrence.due_at)
        summary = completion_summary(self.owner, self.origin.date(), services.local_date(self.room))
        self.assertEqual((summary["done"], summary["automatic"], summary["unrecorded"]), (1, 2, 0))

    def test_confirmed_measurement_cannot_be_reinterpreted_as_bulk_refill(self):
        rule, _, _ = self.setup_rule("water")
        self.generate(rule)
        original = rule.occurrences.first().activity
        # A confirmed legacy measurement keeps its automatic occurrence link after migration.
        original.module = "drink"
        original.payload.update(kind="measured", amount="75", _provenance={"source": "confirmed"})
        original.save(update_fields=["module", "payload"])
        with self.assertRaises(ValidationError):
            self.preview(rule, changes={"kind": "refill"}, include_modified=True)

    def test_individual_setting_edit_remains_automatic_and_worker_keeps_it(self):
        rule, _, _ = self.setup_rule(stock=100)
        self.generate(rule)
        original = rule.occurrences.last().activity
        data = {**original.payload, "client_key": str(original.client_key), "version": original.version,
                "status": "done", "occurred_at": original.occurred_at.isoformat(),
                "product": str(self.product.pk), "quantity": "12"}
        form = RecordForm(data, room=self.room, module="meal", member=self.owner, instance=original, simple=True)
        self.assertTrue(form.is_valid(), form.errors)
        changed, _ = services.save_activity(self.owner, "meal", form, original.pk)
        self.assertEqual(changed.payload["_provenance"]["source"], "automatic")
        self.assertEqual(changed.payload["_provenance"]["time_basis"], "scheduled")
        self.assertIsNone(changed.payload["consumed"])
        self.assertTrue(changed.automatic_occurrence.individually_edited)
        self.assertEqual(self.generate(rule)["created"], 0)
        changed.refresh_from_db()
        self.assertEqual(changed.payload["quantity"], "12")
        self.assertEqual(ledger(records_for(self.room))["items"][0]["balance"], 68)
        self.assertEqual(self.preview(rule)[0].preview["count"], 2)

    def test_confirmation_invalidates_old_bulk_and_preserves_actual_time_on_new_bulk(self):
        from care.services.automatic_worker import run_cycle
        rule, _, _ = self.setup_rule(stock=100)
        self.generate(rule)
        _, token = self.preview(rule)
        occurrence = rule.occurrences.last()
        actual = occurrence.due_at+timedelta(minutes=17)
        activity = automation.confirm_occurrence(self.owner, occurrence.pk,
            expected_version=occurrence.activity.version, actual_at=actual)
        with self.assertRaises(services.Conflict):
            automation.apply_bulk(self.owner, token)
        self.assertEqual(run_cycle()["created"], 0)
        self.assertEqual(ledger(records_for(self.room))["items"][0]["balance"], 70)
        _, fresh_token = self.preview(rule, include_modified=True)
        automation.apply_bulk(self.owner, fresh_token)
        activity.refresh_from_db()
        self.assertEqual(activity.payload["_provenance"]["source"], "confirmed")
        self.assertEqual(activity.payload["_provenance"]["time_basis"], "actual")
        self.assertEqual(activity.occurred_at, actual)
        self.assertIsNone(activity.payload["consumed"])
        self.assertEqual(ledger(records_for(self.room))["items"][0]["balance"], 40)

    def test_cancel_and_manual_replacement_cannot_be_revived_by_worker_or_old_bulk(self):
        from care.services.record_actions import perform
        rule, item, _ = self.setup_rule(stock=100)
        RoutineVersion.objects.create(routine=item.routine, effective_on=self.origin.date(),
                                      snapshot=services.routine_snapshot(item.routine))
        self.generate(rule)
        _, token = self.preview(rule)
        occurrence = rule.occurrences.last()
        old = occurrence.activity
        services.cancel_activity(self.owner, old.pk, old.version, "실제 제공량으로 다시 기록")
        result = perform(self.owner, {"token": str(uuid.uuid4()), "operation": "routine_done", "module": "meal",
            "routine_item": str(item.pk), "date": occurrence.day.isoformat(), "fields": {"quantity": "7"}})
        with self.assertRaises(services.Conflict):
            automation.apply_bulk(self.owner, token)
        self.assertEqual(self.generate(rule)["created"], 0)
        occurrence.refresh_from_db()
        self.assertEqual(occurrence.state, "suppressed")
        run = RoutineRun.objects.get(item=item, date=occurrence.day)
        self.assertEqual(str(run.activity_id), result["id"])
        self.assertNotEqual(run.activity_id, old.pk)
        self.assertEqual(run.activity.payload["_provenance"]["source"], "manual")
        self.assertEqual(ledger(records_for(self.room))["items"][0]["balance"], 73)

    def test_timezone_preference_changes_future_schedule_without_rewriting_history(self):
        rule, _, _ = self.setup_rule()
        changed_at = self.origin+timedelta(days=1)
        self.change_timezone("America/Los_Angeles", at=changed_at)
        versions = list(rule.versions.all())
        self.assertEqual(len(versions), 2)
        self.assertEqual(versions[0].snapshot["schedule"]["timezone"], "Asia/Seoul")
        self.assertEqual(versions[1].snapshot["schedule"]["timezone"], "America/Los_Angeles")
        self.assertEqual(versions[1].effective_at, changed_at)
        self.generate(rule)
        old = rule.occurrences.get(day=self.origin.date())
        future = rule.occurrences.get(day=self.origin.date()+timedelta(days=1))
        self.assertEqual(old.rule_version_id, versions[0].pk)
        self.assertEqual(old.due_at, self.origin.replace(hour=8))
        self.assertEqual(future.rule_version_id, versions[1].pk)
        self.assertEqual(future.due_at.astimezone(ZoneInfo("America/Los_Angeles")).time(), time(8))
        self.assertEqual(self.generate(rule)["created"], 0)

    def test_timezone_change_before_first_worker_retains_the_original_start_date(self):
        self.room.timezone = "America/Los_Angeles"
        self.room.save(update_fields=["timezone"])
        self.origin = self.origin.replace(tzinfo=ZoneInfo("America/Los_Angeles"))
        rule, _, _ = self.setup_rule()
        self.change_timezone("Asia/Seoul", at=self.origin+timedelta(hours=2))
        self.generate(rule)
        original = rule.occurrences.get(day=self.origin.date())
        self.assertEqual(original.due_at, self.origin.replace(hour=8))
        self.assertEqual(original.rule_version.snapshot["schedule"]["timezone"], "America/Los_Angeles")

    def test_preference_change_preserves_confirmation_calendar_for_old_occurrence(self):
        rule, _, _ = self.setup_rule()
        self.generate(rule)
        occurrence = rule.occurrences.first()
        self.change_timezone("America/Los_Angeles")
        actual = occurrence.due_at+timedelta(minutes=12)
        self.assertNotEqual(actual.astimezone(ZoneInfo(self.room.timezone)).date(), occurrence.day)
        confirmed = automation.confirm_occurrence(self.owner, occurrence.pk,
            expected_version=occurrence.activity.version, actual_at=actual)
        self.assertEqual(confirmed.occurred_at, actual)
        self.assertEqual(confirmed.payload["_provenance"]["source"], "confirmed")

    def test_preference_change_preserves_existing_occurrence_on_individual_edit(self):
        rule, _, _ = self.setup_rule()
        self.generate(rule)
        original = rule.occurrences.first().activity
        self.change_timezone("America/Los_Angeles")
        data = {**original.payload, "client_key": str(original.client_key), "version": original.version,
                "status": "done", "occurred_at": original.occurred_at.isoformat(),
                "product": str(self.product.pk), "quantity": "12"}
        form = RecordForm(data, room=self.room, module="meal", member=self.owner, instance=original, simple=True)
        self.assertTrue(form.is_valid(), form.errors)
        edited, _ = services.save_activity(self.owner, "meal", form, original.pk)
        self.assertEqual(edited.payload["quantity"], "12")
        self.assertEqual(edited.occurred_at, original.occurred_at)

    def test_timezone_catchup_does_not_advance_past_pending_new_local_day(self):
        self.origin = self.origin.replace(hour=12)
        rule, _, _ = self.setup_rule()
        changed_at = self.origin+timedelta(hours=8)
        self.change_timezone("America/Los_Angeles", at=changed_at)
        before_due = changed_at+timedelta(hours=4)
        after_due = before_due+timedelta(hours=2)
        self.assertEqual(automation.catch_up_rule(rule.pk, now=before_due, force=True)["created"], 0)
        self.assertEqual(automation.catch_up_rule(rule.pk, now=after_due, force=True)["created"], 1)
        occurrence = rule.occurrences.get()
        self.assertEqual(occurrence.day, self.origin.date())
        self.assertEqual(occurrence.due_at.astimezone(ZoneInfo("America/Los_Angeles")).time(), time(8))

    def test_one_day_catchup_keeps_the_due_slot_after_the_calendar_moves_back(self):
        rule, _, _ = self.setup_rule("water")
        due = self.origin + timedelta(days=1, hours=1)
        earlier = automation.catch_up_rule(rule.pk, now=due - timedelta(seconds=5), force=True)
        self.assertEqual(earlier["created"], 1)
        first = rule.occurrences.get()
        self.change_timezone("America/Los_Angeles", at=due + timedelta(seconds=5))
        for seconds, expected in ((6, 1), (36, 0)):
            result = automation.catch_up_rule(rule.pk, now=due + timedelta(seconds=seconds), max_days=1)
            self.assertEqual(result["created"], expected)
        self.assertTrue(rule.occurrences.filter(pk=first.pk, activity_id=first.activity_id).exists())
        self.assertEqual(rule.occurrences.get(day=due.date()).due_at, due)
        following = datetime.combine(due.date() + timedelta(days=1), time(8), ZoneInfo("America/Los_Angeles"))
        self.assertEqual(automation.catch_up_rule(rule.pk, now=following, force=True)["created"], 1)
        self.assertEqual(rule.occurrences.get(day=following.date()).due_at, following)

    def test_one_day_catchup_batches_advance_through_the_backlog(self):
        rule, _, _ = self.setup_rule()
        for expected in (1, 2, 3):
            result = automation.catch_up_rule(rule.pk, max_days=1, force=True)
            self.assertEqual(result["created"], 1)
            self.assertEqual(rule.occurrences.count(), expected)
        self.assertEqual(automation.catch_up_rule(rule.pk, max_days=1, force=True)["created"], 0)

    def test_recently_checked_rule_does_not_take_a_room_mutation_lock(self):
        rule, _, _ = self.setup_rule()
        self.generate(rule)
        with patch.object(Room.objects, "select_for_update") as lock:
            self.assertEqual(automation.catch_up_rule(rule.pk), {"created": 0, "errors": 0})
        lock.assert_not_called()

    def test_empty_confirmation_post_returns_validation_errors(self):
        rule, _, _ = self.setup_rule()
        self.generate(rule)
        occurrence = rule.occurrences.first()
        response = self.client.post(reverse("automation_confirm", args=[self.room.pk, occurrence.pk]), {})
        self.assertEqual(response.status_code, 422)
        self.assertIn("actual_at", response.context["form"].errors)
        occurrence.refresh_from_db()
        self.assertEqual(occurrence.state, "generated")

    def test_time_budget_retains_unprocessed_days_for_the_next_cycle(self):
        rule, _, _ = self.setup_rule()
        with patch("care.services.automation.clock.monotonic", side_effect=[0, 2]):
            self.assertEqual(automation.catch_up_rule(rule.pk, force=True, deadline=1)["created"], 1)
        rule.refresh_from_db()
        self.assertEqual(rule.cursor_on, self.origin.date()+timedelta(days=1))
        self.assertEqual(self.generate(rule)["created"], 2)
        self.assertEqual(rule.occurrences.count(), 3)

    def test_due_rule_filter_agrees_with_room_entry_at_throttle_boundary(self):
        from django.test import RequestFactory
        from care.services.automatic_worker import run_cycle

        rules = [self.setup_rule()[0] for _ in range(3)]
        at = timezone.now()
        request = RequestFactory().get('/')
        request.user, request.session = self.owner_user, {}
        AutomaticRecordRule.objects.filter(room=self.room).update(last_checked_at=at)
        with patch('django.utils.timezone.now', return_value=at):
            with self.assertNumQueries(1):
                services.get_room(request, self.room.pk)
        with self.assertNumQueries(1):
            self.assertEqual(run_cycle(room_id=self.room.pk, now=at), {'created': 0, 'errors': 0})

        AutomaticRecordRule.objects.filter(pk=rules[0].pk).update(last_checked_at=None)
        AutomaticRecordRule.objects.filter(pk=rules[1].pk).update(last_checked_at=at-timedelta(seconds=30))
        AutomaticRecordRule.objects.filter(pk=rules[2].pk).update(last_checked_at=at-timedelta(seconds=29))
        with patch('django.utils.timezone.now', return_value=at):
            self.assertTrue(services.my_memberships(request).get(room=self.room).has_due_automatic_records)
        with patch('care.services.automation.catch_up_rule', return_value={'created': 0, 'errors': 0}) as catch:
            run_cycle(room_id=self.room.pk, now=at)
            self.assertEqual([call.args[0] for call in catch.call_args_list], [rules[0].pk, rules[1].pk])
            catch.reset_mock()
            run_cycle(room_id=self.room.pk, now=at, force=True)
            self.assertEqual({call.args[0] for call in catch.call_args_list}, {rule.pk for rule in rules})

    def test_bounded_worker_visits_unchecked_rules_before_recent_rules(self):
        from care.services.automatic_worker import run_cycle

        rules = [self.setup_rule()[0] for _ in range(3)]
        visited = []

        def check(rule_id, **options):
            visited.append(rule_id)
            self.assertEqual(options["max_days"], 31)
            AutomaticRecordRule.objects.filter(pk=rule_id).update(last_checked_at=timezone.now())
            return {"created": 1, "errors": 0}

        for _ in range(3):
            with patch("care.services.automatic_worker.time.monotonic", side_effect=[0, 0, 2]), \
                    patch("care.services.automation.catch_up_rule", side_effect=check):
                self.assertEqual(run_cycle(budget_seconds=1, max_days=31), {"created": 1, "errors": 0})
        self.assertEqual(set(visited), {r.pk for r in rules})
        self.assertEqual(len(visited), 3)

    def test_settings_queries_do_not_grow_with_the_number_of_rules(self):
        self.setup_rule()
        url = reverse("automation_settings", args=[self.room.pk])
        with patch("care.services.automation.catch_up_room", return_value={"created": 0}):
            with CaptureQueriesContext(connection) as single:
                self.assertEqual(self.client.get(url).status_code, 200)
            for _ in range(12):
                self.setup_rule()
            with CaptureQueriesContext(connection) as many:
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["rows"]), 13)
        self.assertLessEqual(len(many), len(single)+1)

    def test_disabled_module_checks_are_throttled_without_losing_the_warning(self):
        rule, _, _ = self.setup_rule()
        self.room.module_settings.filter(key="meal").update(enabled=False)
        self.assertEqual(automation.catch_up_rule(rule.pk)["errors"], 1)
        with patch.object(Room.objects, "select_for_update") as lock:
            self.assertEqual(automation.catch_up_rule(rule.pk), {"created": 0, "errors": 0})
        lock.assert_not_called()
        rule.refresh_from_db()
        self.assertTrue(rule.enabled)
        self.assertTrue(rule.last_error)

    def test_expired_budget_preserves_unresolved_failure_warning(self):
        rule, _, _ = self.setup_rule(stock=20)
        self.assertEqual(self.generate(rule)["errors"], 1)
        rule.refresh_from_db()
        warning = rule.last_error
        self.assertTrue(warning)
        with patch("care.services.automation.clock.monotonic", return_value=2):
            automation.catch_up_rule(rule.pk, force=True, deadline=1)
        rule.refresh_from_db()
        self.assertEqual(rule.last_error, warning)

    def test_worker_failure_in_one_rule_does_not_skip_other_rules_in_the_same_room(self):
        from care.services.automatic_worker import run_cycle

        broken = self.setup_rule()[0]
        healthy = self.setup_rule()[0]
        original = automation.catch_up_rule

        def check(rule_id, **options):
            if rule_id == broken.pk:
                raise RuntimeError("Simulated worker failure")
            return original(rule_id, **options)

        with patch("care.services.automation.catch_up_rule", side_effect=check), \
                self.assertLogs("care.services.automatic_worker", level="ERROR"):
            self.assertEqual(run_cycle(), {"created": 3, "errors": 1})
        self.assertEqual(healthy.occurrences.count(), 3)
        self.assertFalse(broken.occurrences.exists())

    def test_bulk_can_correct_a_past_occurrence_after_timezone_moves_the_date_back(self):
        self.origin = timezone.localtime().replace(hour=7, minute=0, second=0, microsecond=0)
        rule, _, _ = self.setup_rule()
        self.assertEqual(self.generate(rule)["created"], 1)
        original_day = self.origin.date()
        self.change_timezone("America/Los_Angeles")
        self.assertGreater(original_day, services.local_date(self.room))
        _, token = self.preview(rule, start=original_day, end=original_day)
        result = automation.apply_bulk(self.owner, token)
        self.assertEqual(result["count"], 1)
        self.assertEqual(rule.occurrences.get().activity.payload["quantity"], "20")

    def test_command_preserves_the_callers_open_transaction(self):
        rule, _, _ = self.setup_rule()
        self.assertTrue(connection.in_atomic_block)
        with patch.object(connection, "close_if_unusable_or_obsolete") as cleanup:
            call_command("tick_autorecords", room=str(self.room.pk), stdout=io.StringIO())
        cleanup.assert_not_called()
        self.assertEqual(rule.occurrences.count(), 3)

    def test_routine_sync_and_missing_activity_keep_nullable_links_supported(self):
        rule, item, _ = self.setup_rule()
        self.generate(rule)
        item.preset = None
        item.save(update_fields=["preset"])
        item.routine.at = time(9)
        item.routine.save(update_fields=["at"])
        automation.sync_routine_automation(item.routine, self.owner)
        self.assertEqual(rule.versions.last().snapshot["schedule"]["at"], "09:00:00")
        occurrence = rule.occurrences.first()
        occurrence.activity = None
        occurrence.save(update_fields=["activity"])
        with self.assertRaises(PermissionDenied):
            automation.confirm_occurrence(self.owner, occurrence.pk, expected_version=1)
