"""Cross-entry-point operations, late failures and real PostgreSQL contention."""
import atexit
import io
import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import datetime, time as day_time, timedelta
from queue import Queue
from secrets import token_urlsafe
from threading import Barrier, Event, current_thread
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.db import InterfaceError, OperationalError, connection, connections, transaction
from django.db.models.query import QuerySet
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from care import services
from care.forms import RoomForm
from care.inventory.ledger import ledger, records_for
from care.models import (
    ActionReceipt, Activity, ActivityRevision, AuditEvent, AutomaticBulkEdit,
    AutomaticOccurrence, AutomaticRecordRule, Membership, Product, RecordPreset,
    Room, Routine, RoutineItem, RoutineRun, RoutineVersion,
)
from care.services import automation, automatic_worker, record_actions
from care.services.records import activity_snapshot
from .test_functional import CareCase


class OperationFixtures:
    def make_rule(self, *, room=None, actor=None, day=None, days=1, stock=None):
        room, actor = room or self.room, actor or self.owner
        day = day or services.local_date(room) - timedelta(days=2)
        origin = datetime.combine(day, day_time(7), ZoneInfo(room.timezone))
        product = Product.objects.create(
            room=room, name="QA dry food", category="meal", energy=380,
            energy_basis="100g", source="Synthetic label",
            stock_item="QA stock" if stock is not None else "",
            stock_unit="g" if stock is not None else "",
        )
        if stock is not None:
            Activity.objects.create(
                room=room, author=actor, module="inventory", status="done",
                occurred_at=origin - timedelta(hours=1),
                payload={"item": "QA stock", "movement": "in", "quantity": str(stock), "unit": "g"},
            )
        preset = RecordPreset.objects.create(
            room=room, module="meal", title="QA portion", product=product,
            data={"quantity": "10", "unit": "g", "food_name": "QA dry food"},
        )
        routine = Routine.objects.create(
            room=room, name="QA routine", at=day_time(8), weekdays=list(range(7)),
            start_date=day, end_date=day + timedelta(days=days - 1), active=True,
        )
        item = RoutineItem.objects.create(routine=routine, module="meal", preset=preset)
        RoutineVersion.objects.create(
            routine=routine, effective_on=day, snapshot=services.routine_snapshot(routine),
        )
        rule = automation.configure_rule(actor, item.pk, enabled=True, preset_id=preset.pk, now=origin)
        return rule, item, preset, origin

    def balance(self):
        return ledger(records_for(self.room))["items"][0]["balance"]

    def mutation_state(self):
        self.room.refresh_from_db()
        return {
            "activities": list(Activity.objects.filter(room=self.room).order_by("pk").values()),
            "revisions": list(ActivityRevision.objects.filter(activity__room=self.room).order_by("pk").values()),
            "runs": list(RoutineRun.objects.filter(item__routine__room=self.room).order_by("pk").values()),
            "occurrences": list(AutomaticOccurrence.objects.filter(rule__room=self.room).order_by("pk").values()),
            "rules": list(AutomaticRecordRule.objects.filter(room=self.room).order_by("pk").values()),
            "versions": list(self.room.automatic_rules.values_list("versions__pk", "versions__snapshot")),
            "audit": list(AuditEvent.objects.filter(room=self.room).order_by("pk").values()),
            "receipts": list(ActionReceipt.objects.filter(room=self.room).order_by("pk").values()),
            "room_revision": self.room.revision,
        }


class OperationFailureContracts(OperationFixtures, CareCase):
    def test_checking_a_receipt_does_not_run_due_automatic_stock_movements(self):
        rule, _, _, _ = self.make_rule(stock=100)
        before = self.mutation_state()
        url = reverse("record_action", args=[self.room.pk])
        response = self.client.post(url, {"check_saved": True, "token": str(uuid.uuid4()), "operation": "quick",
                                          "module": "meal"}, content_type="application/json")
        self.assertEqual(response.json(), {"ok": True, "saved": False})
        self.assertEqual(rule.occurrences.count(), 0)
        self.assertEqual(self.balance(), 100)
        self.assertEqual(self.mutation_state(), before)

    def test_cli_loop_recovers_from_initial_database_and_interface_errors(self):
        rule, _, _, _ = self.make_rule()
        original_iterator = QuerySet.iterator
        for exception in (OperationalError, InterfaceError):
            with self.subTest(exception=exception.__name__):
                attempts = []
                output, errors = io.StringIO(), io.StringIO()

                def transient_iterator(queryset, *args, **kwargs):
                    if queryset.model is AutomaticRecordRule:
                        attempts.append(True)
                        if len(attempts) == 1:
                            raise exception("Synthetic database interruption")
                    return original_iterator(queryset, *args, **kwargs)

                with patch.object(QuerySet, "iterator", new=transient_iterator), \
                        patch("care.management.commands.tick_autorecords.time.sleep", side_effect=[None, KeyboardInterrupt]):
                    call_command("tick_autorecords", loop=True, room=str(self.room.pk),
                                 stdout=output, stderr=errors)
                self.assertEqual(len(attempts), 2)
                self.assertEqual(rule.occurrences.count(), 1)
                self.assertEqual(len(output.getvalue().splitlines()), 1)
                self.assertTrue(errors.getvalue().strip())
                self.assertNotIn("Synthetic database interruption", errors.getvalue())

    def test_cli_single_cycle_database_error_exits_without_false_success_or_diagnostics(self):
        self.make_rule()
        for exception in (OperationalError, InterfaceError):
            with self.subTest(exception=exception.__name__):
                output = io.StringIO()
                with patch.object(QuerySet, "iterator", side_effect=exception("Synthetic database interruption")):
                    with self.assertRaises(CommandError) as raised:
                        call_command("tick_autorecords", room=str(self.room.pk), stdout=output, stderr=io.StringIO())
                self.assertEqual(output.getvalue(), "")
                self.assertNotIn("Synthetic database interruption", str(raised.exception))

    def test_cli_isolates_one_failed_rule_and_retries_without_duplicates(self):
        broken, _, _, _ = self.make_rule()
        healthy, _, _, _ = self.make_rule()
        generate = automation._generate

        def fail_one(rule, *args):
            if rule.pk == broken.pk:
                raise RuntimeError("Synthetic generation interruption")
            return generate(rule, *args)

        with patch("care.services.automation._generate", side_effect=fail_one), \
                patch("care.services.automatic_worker.logger"):
            call_command("tick_autorecords", room=str(self.room.pk), stdout=io.StringIO())
        self.assertEqual(healthy.occurrences.count(), 1)
        self.assertEqual(broken.occurrences.count(), 0)
        call_command("tick_autorecords", room=str(self.room.pk), stdout=io.StringIO())
        self.assertEqual(AutomaticOccurrence.objects.filter(rule__room=self.room).count(), 2)
        self.assertEqual(Activity.objects.filter(room=self.room, module="meal").count(), 2)

    def test_room_entry_worker_failure_does_not_block_manual_action(self):
        broken, _, _, _ = self.make_rule()
        healthy, _, _, _ = self.make_rule()
        generate = automation._generate

        def fail_one(rule, *args):
            if rule.pk == broken.pk:
                raise RuntimeError("Synthetic generation interruption")
            return generate(rule, *args)

        request = {"token": str(uuid.uuid4()), "operation": "start", "module": "walk"}
        with patch("care.services.automation._generate", side_effect=fail_one), \
                patch("care.services.automatic_worker.logger"):
            response = self.client.post(reverse("record_action", args=[self.room.pk]),
                                        json.dumps(request), content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(healthy.occurrences.count(), 1)
        self.assertEqual(broken.occurrences.count(), 0)
        self.assertEqual(Activity.objects.filter(room=self.room, module="walk", status="active").count(), 1)

    def test_failed_oldest_rule_cannot_starve_healthy_rule_in_bounded_cycles(self):
        rules = [self.make_rule()[0], self.make_rule()[0]]
        broken, healthy = sorted(rules, key=lambda row: row.pk)
        actual = automation.catch_up_rule
        clock = [0.0]

        def fail_and_spend_budget(rule_id, **options):
            try:
                if rule_id == broken.pk:
                    raise RuntimeError("Synthetic generation interruption")
                return actual(rule_id, **options)
            finally:
                clock[0] = 2.0

        for _ in range(2):
            clock[0] = 0.0
            with patch("care.services.automatic_worker.time.monotonic", side_effect=lambda: clock[0]), \
                    patch("care.services.automation.catch_up_rule", side_effect=fail_and_spend_budget), \
                    patch("care.services.automatic_worker.logger"):
                automatic_worker.run_cycle(budget_seconds=1, max_days=1)
        self.assertEqual(healthy.occurrences.count(), 1)
        self.assertEqual(broken.occurrences.count(), 0)

    def test_lost_worker_result_does_not_overwrite_a_committed_success_with_failure(self):
        rule, _, _, _ = self.make_rule()
        actual = automation.catch_up_rule

        def committed_without_result(rule_id, **options):
            actual(rule_id, **options)
            raise OperationalError("Synthetic result interruption")

        with patch("care.services.automation.catch_up_rule", side_effect=committed_without_result), \
                patch("care.services.automatic_worker.logger"):
            self.assertEqual(automatic_worker.run_cycle()["errors"], 1)
        rule.refresh_from_db()
        self.assertEqual(rule.last_error, "")
        self.assertIsNotNone(rule.last_checked_at)
        self.assertEqual(rule.occurrences.count(), 1)
        self.assertEqual(automation.catch_up_rule(rule.pk, force=True)["created"], 0)

    def test_failed_attempt_cannot_replace_settings_saved_before_error_bookkeeping(self):
        rule, item, preset, _ = self.make_rule()

        def reconfigured_before_failure_report(rule_id, **options):
            automation.configure_rule(self.owner, item.pk, enabled=True,
                                      preset_id=preset.pk, expected_version=rule.version)
            raise OperationalError("Synthetic result interruption")

        with patch("care.services.automation.catch_up_rule", side_effect=reconfigured_before_failure_report), \
                patch("care.services.automatic_worker.logger"):
            self.assertEqual(automatic_worker.run_cycle()["errors"], 1)
        rule.refresh_from_db()
        self.assertEqual(rule.version, 2)
        self.assertIsNone(rule.last_checked_at)
        self.assertEqual(rule.last_error, "")

    def test_late_generation_database_failure_rolls_back_cursor_stock_and_all_days(self):
        rule, _, _, origin = self.make_rule(days=2, stock=100)
        before = self.mutation_state()
        create = ActivityRevision.objects.create
        calls = [0]

        def fail_second(**values):
            calls[0] += 1
            if calls[0] == 2:
                raise OperationalError("Synthetic write interruption")
            return create(**values)

        with patch("care.services.automation.ActivityRevision.objects.create", side_effect=fail_second):
            with self.assertRaises(OperationalError):
                automation.catch_up_rule(rule.pk, now=origin + timedelta(days=1, hours=2), force=True)
        self.assertEqual(self.mutation_state(), before)
        self.assertEqual(self.balance(), 100)
        result = automation.catch_up_rule(rule.pk, now=origin + timedelta(days=1, hours=2), force=True)
        self.assertEqual(result, {"created": 2, "errors": 0})
        self.assertEqual(self.balance(), 80)
        self.assertEqual(automation.catch_up_rule(rule.pk, force=True)["created"], 0)
        self.assertEqual(rule.occurrences.count(), 2)

    def test_late_bulk_failure_rolls_back_past_future_stock_audit_and_retry_receipt(self):
        rule, _, preset, origin = self.make_rule(days=2, stock=100)
        automation.catch_up_rule(rule.pk, force=True)
        batch, token = automation.preview_bulk(
            self.owner, rule.pk, start=origin.date(), end=origin.date() + timedelta(days=1),
            changes={"quantity": "20"}, update_future=True,
        )
        before = self.mutation_state()
        with patch.object(AutomaticBulkEdit, "save", side_effect=OperationalError("Synthetic write interruption")):
            with self.assertRaises(OperationalError):
                automation.apply_bulk(self.owner, token)
        self.assertEqual(self.mutation_state(), before)
        batch.refresh_from_db()
        self.assertIsNone(batch.applied_at)
        self.assertEqual(batch.result, {})
        self.assertEqual(self.balance(), 80)
        result = automation.apply_bulk(self.owner, token)
        after = self.mutation_state()
        self.assertEqual(automation.apply_bulk(self.owner, token), result)
        self.assertEqual(self.mutation_state(), after)
        self.assertEqual(result["count"], 2)
        self.assertTrue(result["future_updated"])
        self.assertEqual(self.balance(), 60)
        preset.refresh_from_db()
        self.assertEqual(preset.data["quantity"], "10")
        self.assertEqual(rule.versions.last().snapshot["payload"]["quantity"], "20")

    def test_http_receipt_failure_has_no_stock_effect_and_same_request_can_retry(self):
        rule, _, preset, _ = self.make_rule(stock=100)
        automation.configure_rule(self.owner, rule.item_id, enabled=False, expected_version=rule.version)
        request = {"token": str(uuid.uuid4()), "operation": "quick", "module": "meal", "preset_id": str(preset.pk)}
        url = reverse("record_action", args=[self.room.pk])
        before = self.mutation_state()
        with patch("care.services.record_actions.ActionReceipt.objects.create",
                   side_effect=OperationalError("Synthetic write interruption")):
            response = self.client.post(url, json.dumps(request), content_type="application/json")
        self.assertEqual(response.status_code, 503)
        self.assertNotContains(response, "Synthetic write interruption", status_code=503)
        self.assertEqual(self.mutation_state(), before)
        for _ in range(2):
            response = self.client.post(url, json.dumps(request), content_type="application/json")
            self.assertEqual(response.status_code, 200)
        self.assertEqual(Activity.objects.filter(room=self.room, module="meal").count(), 1)
        self.assertEqual(ActionReceipt.objects.filter(room=self.room, token=request["token"]).count(), 1)
        self.assertEqual(self.balance(), 90)

    def test_server_action_preserves_subsecond_order_after_stock_receipt(self):
        rule, _, preset, _ = self.make_rule(stock=0)
        automation.configure_rule(self.owner, rule.item_id, enabled=False, expected_version=rule.version)
        second = timezone.now().replace(microsecond=0)
        received_at = second + timedelta(microseconds=100000)
        action_at = second + timedelta(microseconds=200000)
        Activity.objects.create(
            room=self.room, author=self.owner, module="inventory", status="done", occurred_at=received_at,
            payload={"item": "QA stock", "movement": "in", "quantity": "10", "unit": "g"},
        )
        request = {"token": str(uuid.uuid4()), "operation": "quick", "module": "meal", "preset_id": str(preset.pk)}
        with patch("django.utils.timezone.now", return_value=action_at):
            response = self.client.post(reverse("record_action", args=[self.room.pk]),
                                        json.dumps(request), content_type="application/json")
            self.assertEqual(response.status_code, 200, response.json())
            self.assertEqual(self.balance(), 0)
        record = Activity.objects.get(room=self.room, module="meal")
        self.assertEqual(record.occurred_at, action_at)

    def test_scheduled_http_partial_failure_then_retry_preserves_successful_rule(self):
        broken, _, _, _ = self.make_rule()
        healthy, _, _, _ = self.make_rule()
        generate = automation._generate

        def fail_one(rule, *args):
            if rule.pk == broken.pk:
                raise OperationalError("Synthetic write interruption")
            return generate(rule, *args)

        credential = token_urlsafe(48)
        with override_settings(AUTOMATIC_RECORD_CRON_SECRET=credential):
            url = reverse("scheduled_automatic_records")
            with patch("care.services.automation._generate", side_effect=fail_one), \
                    patch("care.services.automatic_worker.logger"):
                response = self.client.post(url, HTTP_AUTHORIZATION="Bearer " + credential)
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()["errors"], 1)
            self.assertEqual(healthy.occurrences.count(), 1)
            self.assertEqual(broken.occurrences.count(), 0)
            AutomaticRecordRule.objects.filter(room=self.room).update(last_checked_at=None)
            response = self.client.post(url, HTTP_AUTHORIZATION="Bearer " + credential)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(AutomaticOccurrence.objects.filter(rule__room=self.room).count(), 2)
        self.assertEqual(Activity.objects.filter(room=self.room, module="meal").count(), 2)


class OperationHTTPContracts(OperationFixtures, CareCase):
    def foreign_routine(self, day):
        routine = Routine.objects.create(
            room=self.other_room, name="QA other routine", at=day_time(8),
            weekdays=list(range(7)), start_date=day, active=True,
        )
        item = RoutineItem.objects.create(routine=routine, module="meal")
        RoutineVersion.objects.create(
            routine=routine, effective_on=day, snapshot=services.routine_snapshot(routine),
        )
        return routine, item

    def test_automation_edit_http_versions_opt_in_and_keeps_manual_provenance_distinct(self):
        routine = self.routine(modules=("meal",))
        item = routine.items.get(module="meal")
        preset = RecordPreset.objects.create(
            room=self.room, module="meal", title="QA automatic portion", product=self.product,
            data={"food_name": self.product.name, "quantity": "10", "unit": "g"},
        )
        url = reverse("automation_edit", args=[self.room.pk, item.pk])
        listing = reverse("automation_settings", args=[self.room.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["form"].initial["version"], 0)
        self.assertFalse(response.context["form"].initial["enabled"])
        enabled = {"enabled": "on", "preset": str(preset.pk), "version": 0}
        before = self.mutation_state()
        self.assertEqual(self.client.post(listing, enabled).status_code, 200)
        self.assertEqual(self.mutation_state(), before)
        self.assertRedirects(self.client.post(url, enabled), listing, fetch_redirect_response=False)
        rule = AutomaticRecordRule.objects.get(item=item)
        self.assertEqual((rule.enabled, rule.version, rule.configured_by_id), (True, 1, self.owner.pk))
        self.assertEqual(rule.versions.count(), 1)
        self.assertTrue(rule.versions.get(number=1).snapshot["enabled"])
        self.assertEqual(self.client.post(url, enabled).status_code, 409)

        due = datetime.combine(routine.start_date, routine.at, ZoneInfo(self.room.timezone))
        with patch("django.utils.timezone.now", return_value=due + timedelta(minutes=1)):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.context["form"].initial["enabled"])
            occurrence = rule.occurrences.get()
            automatic = occurrence.activity
            self.assertEqual(occurrence.state, "generated")
            self.assertEqual(automatic.payload["_provenance"]["source"], "automatic")
            self.assertEqual(automatic.payload["_provenance"]["time_basis"], "scheduled")
            self.assertIsNone(automatic.performer_id)
            self.assertIsNone(automatic.payload["consumed"])
            self.assertEqual(automatic.occurred_at, due)
            historical = activity_snapshot(automatic)
            disabled = {"preset": str(preset.pk), "version": 1}
            self.assertRedirects(self.client.post(url, disabled), listing, fetch_redirect_response=False)
            self.assertEqual(self.client.post(url, disabled).status_code, 409)
            response = self.client.get(url)
            self.assertFalse(response.context["form"].initial["enabled"])
            self.assertEqual(response.context["form"].initial["version"], 2)

        rule.refresh_from_db()
        self.assertEqual((rule.enabled, rule.version, rule.versions.count()), (False, 2, 2))
        self.assertFalse(rule.versions.get(number=2).snapshot["enabled"])
        self.assertEqual(AuditEvent.objects.filter(room=self.room, action="automatic.configured").count(), 2)
        manual_day = routine.start_date + timedelta(days=1)
        request = {"token": str(uuid.uuid4()), "operation": "routine_done", "module": "meal",
                   "routine_item": str(item.pk), "date": manual_day.isoformat(), "preset_id": str(preset.pk)}
        with patch("django.utils.timezone.now", return_value=due + timedelta(days=2, hours=1)):
            response = self.client.post(reverse("record_action", args=[self.room.pk]),
                                        json.dumps(request), content_type="application/json")
            self.assertEqual(response.status_code, 200, response.json())
            manual = Activity.objects.get(pk=response.json()["id"])
            self.assertEqual(manual.payload["_provenance"]["source"], "manual")
            self.assertEqual(manual.payload["_provenance"]["time_basis"], "scheduled")
            self.assertFalse(AutomaticOccurrence.objects.filter(activity=manual).exists())
            self.assertEqual(automation.catch_up_rule(rule.pk, force=True), {"created": 0, "errors": 0})
        automatic.refresh_from_db()
        self.assertEqual(activity_snapshot(automatic), historical)
        self.assertEqual(rule.occurrences.count(), 1)
        self.assertEqual(Activity.objects.filter(room=self.room, module="meal").count(), 2)
        self.assertEqual(RoutineRun.objects.get(item=item, date=manual_day).activity_id, manual.pk)

        _, foreign_item = self.foreign_routine(routine.start_date)
        for room_id in (self.room.pk, self.other_room.pk):
            foreign_url = reverse("automation_edit", args=[room_id, foreign_item.pk])
            self.assertEqual(self.client.get(foreign_url).status_code, 404)
            self.assertEqual(self.client.post(foreign_url, enabled).status_code, 404)
        self.assertFalse(AutomaticRecordRule.objects.filter(item=foreign_item).exists())

    def test_preset_edit_http_versions_future_settings_without_rewriting_stock_history(self):
        rule, _, preset, _ = self.make_rule(stock=100)
        automation.catch_up_rule(rule.pk, force=True)
        record = Activity.objects.get(room=self.room, module="meal")
        historical = activity_snapshot(record)
        url = reverse("preset_edit", args=[self.room.pk, "meal", preset.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["form"].initial["version"], 1)
        data = {"title": "QA revised portion", "active": "on", "is_default": "on",
                "version": 1, "product": str(preset.product_id), "quantity": "20", "unit": "g"}
        response = self.client.post(url, data)
        self.assertRedirects(response, reverse("record_presets", args=[self.room.pk, "meal"]),
                             fetch_redirect_response=False)
        preset.refresh_from_db()
        rule.refresh_from_db()
        self.assertEqual((preset.title, preset.version, preset.data["quantity"]), ("QA revised portion", 2, "20"))
        self.assertTrue(preset.is_default)
        self.assertEqual(rule.version, 2)
        self.assertEqual(rule.versions.last().snapshot["payload"]["quantity"], "20")
        self.assertEqual(self.client.post(url, data).status_code, 409)
        preset.refresh_from_db()
        self.assertEqual(preset.version, 2)
        self.assertEqual(rule.versions.count(), 2)
        self.assertEqual(AuditEvent.objects.filter(room=self.room, action="preset.updated").count(), 1)
        record.refresh_from_db()
        self.assertEqual(activity_snapshot(record), historical)
        self.assertEqual(record.revisions.count(), 1)
        self.assertEqual(self.balance(), 90)

        foreign = RecordPreset.objects.create(room=self.other_room, module="meal", title="QA other portion",
                                              data={"food_name": "QA other food", "quantity": "5", "unit": "g"})
        for room_id in (self.room.pk, self.other_room.pk):
            foreign_url = reverse("preset_edit", args=[room_id, "meal", foreign.pk])
            self.assertEqual(self.client.get(foreign_url).status_code, 404)
            self.assertEqual(self.client.post(foreign_url, data).status_code, 404)
        foreign.refresh_from_db()
        self.assertEqual((foreign.title, foreign.version, foreign.data["quantity"]), ("QA other portion", 1, "5"))

    def test_routine_edit_http_keeps_old_runs_and_rejects_stale_or_foreign_updates(self):
        rule, item, preset, origin = self.make_rule(stock=100)
        automation.catch_up_rule(rule.pk, force=True)
        routine = item.routine
        old_snapshot = services.effective_routine(routine, origin.date())
        record = Activity.objects.get(room=self.room, module="meal")
        historical = activity_snapshot(record)
        url = reverse("routine_edit", args=[self.room.pk, routine.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["form"].initial["version"], 1)
        data = {"name": "QA revised routine", "at": "15:30", "weekdays": [str(day) for day in range(7)],
                "modules": ["meal"], "preset": str(preset.pk), "active": "on", "version": 1,
                "end_date": (services.local_date(self.room) + timedelta(days=3)).isoformat(),
                "assignee": str(self.admin.pk), "note": "QA schedule update"}
        response = self.client.post(url, data)
        self.assertRedirects(response, reverse("routines", args=[self.room.pk]), fetch_redirect_response=False)
        routine.refresh_from_db()
        rule.refresh_from_db()
        self.assertEqual((routine.name, routine.version, routine.at), ("QA revised routine", 2, day_time(15, 30)))
        self.assertEqual(routine.assignee_id, self.admin.pk)
        self.assertEqual(routine.start_date, origin.date())
        self.assertEqual(list(routine.items.filter(active=True).values_list("pk", flat=True)), [item.pk])
        self.assertEqual(services.effective_routine(routine, origin.date()), old_snapshot)
        self.assertEqual(rule.versions.last().snapshot["schedule"]["at"], "15:30:00")
        self.assertEqual(self.client.post(url, data).status_code, 409)
        routine.refresh_from_db()
        self.assertEqual(routine.version, 2)
        self.assertEqual(routine.versions.count(), 2)
        self.assertEqual(rule.versions.count(), 2)
        self.assertEqual(AuditEvent.objects.filter(room=self.room, action="routine.updated").count(), 1)
        record.refresh_from_db()
        self.assertEqual(activity_snapshot(record), historical)
        self.assertEqual(RoutineRun.objects.get(item=item, date=origin.date()).activity_id, record.pk)
        self.assertEqual(self.balance(), 90)

        foreign, _ = self.foreign_routine(origin.date())
        for room_id in (self.room.pk, self.other_room.pk):
            foreign_url = reverse("routine_edit", args=[room_id, foreign.pk])
            self.assertEqual(self.client.get(foreign_url).status_code, 404)
            self.assertEqual(self.client.post(foreign_url, data).status_code, 404)
        foreign.refresh_from_db()
        self.assertEqual((foreign.name, foreign.version), ("QA other routine", 1))

    def test_routine_link_http_reuses_one_record_without_new_stock_effect_or_foreign_link(self):
        rule, item, preset, origin = self.make_rule(stock=100)
        automation.configure_rule(self.owner, item.pk, enabled=False, expected_version=rule.version)
        request = {"token": str(uuid.uuid4()), "operation": "quick", "module": "meal",
                   "preset_id": str(preset.pk), "fields": {"occurred_at": (origin + timedelta(hours=1)).isoformat()}}
        response = self.client.post(reverse("record_action", args=[self.room.pk]),
                                    json.dumps(request), content_type="application/json")
        self.assertEqual(response.status_code, 200, response.json())
        record = Activity.objects.get(pk=response.json()["id"])
        historical = activity_snapshot(record)
        url = reverse("routine_link", args=[self.room.pk, item.pk])
        day = origin.date().isoformat()
        response = self.client.get(url, {"date": day})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, str(record.pk))
        data = {"date": day, "activity": str(record.pk)}
        for _ in range(2):
            response = self.client.post(url, data)
            self.assertRedirects(response, reverse("routines", args=[self.room.pk]) + "?date=" + day,
                                 fetch_redirect_response=False)
        self.assertEqual(RoutineRun.objects.filter(item=item, date=origin.date()).count(), 1)
        self.assertEqual(RoutineRun.objects.get(item=item, date=origin.date()).activity_id, record.pk)
        self.assertEqual(Activity.objects.filter(room=self.room, module="meal").count(), 1)
        self.assertEqual(AuditEvent.objects.filter(room=self.room, action="routine.linked").count(), 1)
        record.refresh_from_db()
        self.assertEqual(activity_snapshot(record), historical)
        self.assertEqual(record.revisions.count(), 1)
        self.assertEqual(self.balance(), 90)

        _, foreign_item = self.foreign_routine(origin.date())
        foreign_record = Activity.objects.create(
            room=self.other_room, author=self.other_room.members.get(role="owner"), module="meal",
            status="done", occurred_at=origin + timedelta(hours=1),
            payload={"food_name": "QA other food", "quantity": "5", "unit": "g"},
        )
        response = self.client.post(url, {"date": day, "activity": str(foreign_record.pk)})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["problem"])
        for room_id in (self.room.pk, self.other_room.pk):
            foreign_url = reverse("routine_link", args=[room_id, foreign_item.pk])
            self.assertEqual(self.client.get(foreign_url, {"date": day}).status_code, 404)
            self.assertEqual(self.client.post(foreign_url, data).status_code, 404)
        self.assertFalse(RoutineRun.objects.filter(activity=foreign_record).exists())
        self.assertFalse(RoutineRun.objects.filter(item=foreign_item).exists())
        self.assertEqual(RoutineRun.objects.get(item=item, date=origin.date()).activity_id, record.pk)
        self.assertEqual(self.balance(), 90)


class PostgreSQLOperationContention(OperationFixtures, TransactionTestCase):
    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("Requires independent PostgreSQL connections and row locks.")
        user = get_user_model().objects.create_user(username="operation_contract_owner")
        form = RoomForm({"name": "QA operations", "species": "dog", "timezone": "Asia/Seoul", "use_defaults": "on"})
        self.assertTrue(form.is_valid(), form.errors)
        self.room = services.create_room(user, form)
        self.owner = self.room.members.get(role="owner")
        self.room.module_settings.update(enabled=True)
        self.room.module_versions.update(effective_at=timezone.now() - timedelta(days=10))
        self.clients = [Client(), Client()]
        for client in self.clients:
            client.force_login(user)

    def race(self, *operations):
        ready, pids = Barrier(len(operations) + 1), Queue()

        def run(operation):
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout = '6s'")
                    cursor.execute("SET statement_timeout = '9s'")
                    cursor.execute("SELECT pg_backend_pid()")
                    pids.put(cursor.fetchone()[0])
                ready.wait(timeout=5)
                return operation()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=len(operations)) as executor:
            with transaction.atomic():
                Room.objects.select_for_update().get(pk=self.room.pk)
                futures = [executor.submit(run, operation) for operation in operations]
                ready.wait(timeout=5)
                process_ids = [pids.get(timeout=3) for _ in operations]
                self.assertEqual(len(set(process_ids)), len(operations))
                until = time.monotonic() + 3
                while True:
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT pg_stat_clear_snapshot()")
                        cursor.execute("SELECT pid, wait_event_type FROM pg_stat_activity WHERE pid = ANY(%s)", [process_ids])
                        waiting = dict(cursor.fetchall())
                    if all(waiting.get(pid) == "Lock" for pid in process_ids):
                        break
                    self.assertLess(time.monotonic(), until, "Operations did not reach the real shared room lock.")
                    time.sleep(.01)
            return [future.result(timeout=10) for future in futures]

    def test_server_worker_thread_recovers_stops_and_restarts_without_duplicate_records(self):
        rule, _, _, _ = self.make_rule(stock=100)
        original_worker = automatic_worker._worker
        self.assertTrue(original_worker is None or not original_worker[0].is_alive())
        original_cycle, original_iterator = automatic_worker.run_cycle, QuerySet.iterator
        failed, completed = Event(), Queue()
        process_ids, database_wrappers, workers = [], [], []
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            main_pid = cursor.fetchone()[0]

        def fail_first_rule_query(queryset, *args, **kwargs):
            if (queryset.model is AutomaticRecordRule and
                    current_thread().name == "petnote-automatic-records" and not failed.is_set()):
                failed.set()
                raise OperationalError("Synthetic worker connection interruption")
            return original_iterator(queryset, *args, **kwargs)

        def observe_real_cycle(*args, **kwargs):
            wrapper = connections["default"]
            database_wrappers.append(wrapper)
            with wrapper.cursor() as cursor:
                cursor.execute("SET lock_timeout = '3s'")
                cursor.execute("SET statement_timeout = '5s'")
                cursor.execute("SELECT pg_backend_pid()")
                process_ids.append(cursor.fetchone()[0])
            result = original_cycle(*args, **kwargs)
            completed.put(result)
            return result

        with patch.object(QuerySet, "iterator", new=fail_first_rule_query), \
                patch("care.services.automatic_worker.run_cycle", side_effect=observe_real_cycle), \
                patch("care.services.automatic_worker.logger") as logger:
            try:
                stop = automatic_worker.start_worker(interval=5)
                workers.append(automatic_worker._worker)
                thread = workers[-1][0]
                self.assertIs(automatic_worker.start_worker(interval=5), stop)
                self.assertIs(automatic_worker._worker[0], thread)
                self.assertTrue(failed.wait(timeout=3), "Worker did not reach its first database query.")
                self.assertEqual(completed.get(timeout=12), {"created": 1, "errors": 0})
                self.assertEqual(rule.occurrences.count(), 1)
                record_ids = list(Activity.objects.filter(room=self.room, module="meal").values_list("pk", flat=True))
                self.assertEqual(len(record_ids), 1)
                self.assertEqual(self.balance(), 90)
                stop.set()
                thread.join(timeout=6)
                self.assertFalse(thread.is_alive())
                self.assertTrue(all(wrapper.connection is None for wrapper in database_wrappers))
                # The restart performs a real rule check, even inside the normal 30-second throttle.
                AutomaticRecordRule.objects.filter(pk=rule.pk).update(last_checked_at=None)
                restarted_stop = automatic_worker.start_worker(interval=5)
                workers.append(automatic_worker._worker)
                restarted_thread = workers[-1][0]
                self.assertIsNot(restarted_stop, stop)
                self.assertIsNot(restarted_thread, thread)
                self.assertEqual(completed.get(timeout=12), {"created": 0, "errors": 0})
                restarted_stop.set()
                restarted_thread.join(timeout=6)
                self.assertFalse(restarted_thread.is_alive())
                self.assertGreaterEqual(len(process_ids), 3)
                self.assertNotIn(main_pid, process_ids)
                self.assertTrue(all(wrapper.connection is None for wrapper in database_wrappers))
                self.assertEqual(list(Activity.objects.filter(room=self.room, module="meal").values_list("pk", flat=True)), record_ids)
                self.assertEqual(rule.occurrences.count(), 1)
                self.assertEqual(self.balance(), 90)
                logger.error.assert_called_once_with("Automatic record worker will retry")
            finally:
                for _, stop in workers:
                    stop.set()
                for thread, stop in workers:
                    thread.join(timeout=6)
                    atexit.unregister(stop.set)
                with automatic_worker._start_lock:
                    automatic_worker._worker = original_worker
                self.assertFalse(any(thread.is_alive() for thread, _ in workers), "Owned worker thread did not stop.")

    def test_manual_http_completion_and_worker_share_one_occurrence_and_stock_effect(self):
        rule, item, _, origin = self.make_rule(stock=100)
        AutomaticRecordRule.objects.filter(pk=rule.pk).update(last_checked_at=timezone.now())
        request = {"token": str(uuid.uuid4()), "operation": "routine_done", "module": "meal",
                   "routine_item": str(item.pk), "date": origin.date().isoformat()}
        url = reverse("record_action", args=[self.room.pk])
        response, result = self.race(
            lambda: self.clients[0].post(url, json.dumps(request), content_type="application/json"),
            lambda: automation.catch_up_rule(rule.pk, now=origin + timedelta(hours=2), force=True),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(result["errors"], 0)
        occurrence = AutomaticOccurrence.objects.get(rule=rule)
        record = Activity.objects.get(room=self.room, module="meal")
        self.assertEqual(RoutineRun.objects.get(item=item, date=origin.date()).activity_id, record.pk)
        self.assertIn(occurrence.state, ("generated", "manual"))
        self.assertEqual(self.balance(), 90)
        repeated = self.clients[0].post(url, json.dumps(request), content_type="application/json")
        self.assertEqual(repeated.status_code, 200)
        self.assertTrue(repeated.json()["replayed"])
        self.assertEqual(automation.catch_up_rule(rule.pk, force=True)["created"], 0)
        self.assertEqual(Activity.objects.filter(room=self.room, module="meal").count(), 1)
        self.assertEqual(self.balance(), 90)

    def test_two_guardians_completing_one_slot_share_one_record_and_stock_movement(self):
        rule, item, _, origin = self.make_rule(stock=100)
        automation.configure_rule(self.owner, item.pk, enabled=False, expected_version=rule.version)
        other_user = get_user_model().objects.create_user(username="care_peer")
        other = Membership.objects.create(room=self.room, user=other_user, role="guest", display_name="돌봄 구성원")
        self.clients[1].force_login(other_user)
        self.room.refresh_from_db()
        revision = self.room.revision
        url = reverse("record_action", args=[self.room.pk])
        requests = [{"operation": "routine_done", "token": str(uuid.uuid4()), "module": "meal",
                     "date": origin.date().isoformat(), "routine_item": str(item.pk)} for _ in self.clients]
        def submit(index):
            return self.clients[index].post(url, requests[index], content_type="application/json")
        results = self.race(lambda: submit(0), lambda: submit(1))
        self.assertEqual([response.status_code for response in results], [200, 200])
        self.assertEqual(sorted(response.json()["created"] for response in results), [False, True])
        record = Activity.objects.get(room=self.room, module="meal")
        winner = next(i for i, response in enumerate(results) if response.json()["created"])
        self.assertEqual(record.author_id, (self.owner.pk, other.pk)[winner])
        self.assertEqual(RoutineRun.objects.get(item=item, date=origin.date()).activity_id, record.pk)
        self.assertEqual((record.version, record.revisions.count(), self.balance()), (1, 1, 90))
        self.assertEqual(set(ActionReceipt.objects.filter(activity=record).values_list("actor_id", flat=True)),
                         {self.owner.pk, other.pk})
        self.assertTrue(all(submit(i).json()["replayed"] for i in range(2)))
        self.room.refresh_from_db()
        self.assertEqual(self.room.revision, revision + 1)

    def test_timer_finish_and_cancel_http_allow_only_one_versioned_transition(self):
        start = record_actions.perform(self.owner, {"token": str(uuid.uuid4()), "operation": "start", "module": "walk"})
        started = Activity.objects.get(pk=start["id"])
        before = activity_snapshot(started)
        revisions_before = started.revisions.count()
        response = self.clients[0].get(reverse("quick_finish", args=[self.room.pk, started.pk]), {"finish": "1"})
        self.assertEqual(response.status_code, 200)
        form = response.context["form"]
        self.assertFalse(form.is_bound)
        self.assertEqual(form.initial["occurred_at"], started.occurred_at)
        self.assertEqual(form.initial["version"], start["version"])
        self.assertEqual(form.initial["status"], "done")
        self.assertIsNotNone(form.initial["ended_at"])
        started.refresh_from_db()
        self.assertEqual((started.status, started.version), ("active", start["version"]))
        self.assertEqual(activity_snapshot(started), before)
        self.assertEqual(started.revisions.count(), revisions_before)
        request = {"token": str(uuid.uuid4()), "operation": "finish", "module": "walk",
                   "activity_id": start["id"], "version": start["version"]}
        action_url = reverse("record_action", args=[self.room.pk])
        undo_url = reverse("quick_undo", args=[self.room.pk, start["id"]])
        finish, undo = self.race(
            lambda: self.clients[0].post(action_url, json.dumps(request), content_type="application/json"),
            lambda: self.clients[1].post(undo_url, {"version": start["version"]}),
        )
        self.assertEqual(sum(response.status_code == 200 for response in (finish, undo)), 1)
        self.assertIn(finish.status_code, (200, 403))
        self.assertIn(undo.status_code, (200, 409))
        record = Activity.objects.get(pk=start["id"])
        self.assertEqual(record.version, 2)
        self.assertEqual(record.revisions.count(), 2)
        self.assertEqual(record.voided, undo.status_code == 200)
        self.assertEqual(record.status, "done" if finish.status_code == 200 else "active")

    def test_distinct_http_consumptions_cannot_overdraw_and_failed_token_can_retry(self):
        rule, _, preset, _ = self.make_rule(stock=15)
        automation.configure_rule(self.owner, rule.item_id, enabled=False, expected_version=rule.version)
        requests = [{"token": str(uuid.uuid4()), "operation": "quick", "module": "meal",
                     "preset_id": str(preset.pk)} for _ in range(2)]
        url = reverse("record_action", args=[self.room.pk])
        responses = self.race(*[
            lambda index=index: self.clients[index].post(url, json.dumps(requests[index]),
                                                         content_type="application/json")
            for index in range(2)
        ])
        self.assertEqual(sorted(response.status_code for response in responses), [200, 422])
        self.assertEqual(Activity.objects.filter(room=self.room, module="meal").count(), 1)
        self.assertEqual(ActionReceipt.objects.filter(room=self.room).count(), 1)
        self.assertEqual(self.balance(), 5)
        Activity.objects.create(
            room=self.room, author=self.owner, module="inventory", status="done",
            payload={"item": "QA stock", "movement": "in", "quantity": "10", "unit": "g"},
        )
        failed_index = next(index for index, response in enumerate(responses) if response.status_code == 422)
        for _ in range(2):
            response = self.clients[failed_index].post(url, json.dumps(requests[failed_index]),
                                                       content_type="application/json")
            self.assertEqual(response.status_code, 200, response.json())
        self.assertEqual(Activity.objects.filter(room=self.room, module="meal").count(), 2)
        self.assertEqual(ActionReceipt.objects.filter(room=self.room).count(), 2)
        self.assertEqual(self.balance(), 5)

    def test_revocation_and_worker_recheck_current_authority_under_same_lock(self):
        user = get_user_model().objects.create_user(username="operation_contract_admin")
        admin = Membership.objects.create(room=self.room, user=user, role="admin", display_name="QA manager")
        rule, _, _, origin = self.make_rule(actor=admin, days=2, stock=100)
        self.race(
            lambda: services.change_member(self.owner, admin.pk, "demote"),
            lambda: automation.catch_up_rule(rule.pk, now=origin + timedelta(hours=2), force=True),
        )
        before = Activity.objects.filter(room=self.room, module="meal").count()
        self.assertIn(before, (0, 1))
        automation.catch_up_rule(rule.pk, now=origin + timedelta(days=1, hours=2), force=True)
        rule.refresh_from_db()
        self.assertFalse(rule.enabled)
        self.assertEqual(Activity.objects.filter(room=self.room, module="meal").count(), before)
        self.assertFalse(rule.versions.last().snapshot["enabled"])

    def test_bulk_future_apply_and_worker_cannot_commit_mixed_preview(self):
        rule, _, _, origin = self.make_rule(days=2, stock=100)
        automation.catch_up_rule(rule.pk, now=origin + timedelta(hours=2), force=True)
        _, token = automation.preview_bulk(
            self.owner, rule.pk, start=origin.date(), end=origin.date(),
            changes={"quantity": "20"}, update_future=True, now=origin + timedelta(days=1),
        )

        def apply():
            try:
                return automation.apply_bulk(self.owner, token, now=origin + timedelta(days=1))
            except services.Conflict:
                return "conflict"

        applied, generated = self.race(
            apply,
            lambda: automation.catch_up_rule(rule.pk, now=origin + timedelta(days=1, hours=2), force=True),
        )
        self.assertEqual(generated, {"created": 1, "errors": 0})
        quantities = list(Activity.objects.filter(room=self.room, module="meal").values_list("payload__quantity", flat=True))
        if applied == "conflict":
            self.assertEqual(quantities, ["10", "10"])
            self.assertEqual(rule.versions.count(), 1)
            self.assertEqual(self.balance(), 80)
        else:
            self.assertTrue(applied["future_updated"])
            self.assertEqual(quantities, ["20", "20"])
            self.assertEqual(rule.versions.count(), 2)
            self.assertEqual(self.balance(), 60)

    def test_locked_first_room_does_not_block_healthy_room_within_worker_budget(self):
        blocked, _, _, origin = self.make_rule()
        AutomaticRecordRule.objects.filter(pk=blocked.pk).update(cursor_on=origin.date(), last_error="QA pending review")
        user = get_user_model().objects.create_user(username="operation_contract_other")
        form = RoomForm({"name": "QA other room", "species": "cat", "timezone": "Asia/Seoul", "use_defaults": "on"})
        self.assertTrue(form.is_valid(), form.errors)
        other = services.create_room(user, form)
        other.module_versions.update(effective_at=timezone.now() - timedelta(days=10))
        healthy, _, _, _ = self.make_rule(room=other, actor=other.members.get(role="owner"))
        AutomaticRecordRule.objects.filter(pk=healthy.pk).update(last_checked_at=timezone.now() - timedelta(days=1))

        def run():
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout = '3s'")
                    cursor.execute("SET statement_timeout = '5s'")
                return automatic_worker.run_cycle(budget_seconds=.8, max_days=1)
            finally:
                connections.close_all()

        completed_while_locked = False
        with ThreadPoolExecutor(max_workers=1) as executor:
            with transaction.atomic():
                Room.objects.select_for_update().get(pk=self.room.pk)
                future = executor.submit(run)
                try:
                    result = future.result(timeout=1.8)
                    completed_while_locked = True
                    healthy_count = AutomaticOccurrence.objects.filter(rule=healthy).count()
                except FutureTimeout:
                    healthy_count = 0
            result = future.result(timeout=6)
        self.assertTrue(completed_while_locked, "A locked room consumed the cycle before a healthy room could run.")
        self.assertEqual(healthy_count, 1)
        self.assertEqual(result["created"], 1)
        self.assertFalse(blocked.occurrences.exists())
        blocked.refresh_from_db()
        self.assertIsNone(blocked.last_checked_at)
        self.assertEqual(blocked.cursor_on, origin.date())
        self.assertEqual(blocked.last_error, "QA pending review")
