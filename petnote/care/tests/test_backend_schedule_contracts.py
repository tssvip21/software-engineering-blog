"""HTTP schedule edits, personal notices, and recoverable transaction failures."""
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo
from uuid import uuid4
from unittest.mock import patch

from django.db import OperationalError
from django.urls import reverse
from django.utils import timezone

from care import services
from care.forms import RoutineForm
from care.services import schedule
from care.models import Activity, AuditEvent, CareCadence, NoticeDismissal, Room

from .test_functional import CareCase


class BackendScheduleContracts(CareCase):
    def create_cadence(self):
        data = {
            "activity": "hygiene:task:teeth", "title": "검수 양치 알림",
            "interval": "7", "unit": "days", "active": "on",
            "first_due": (services.local_date(self.room) + timedelta(days=1)).isoformat(),
        }
        url = reverse("cadence_new", args=[self.room.pk])
        before = self.schedule_state()
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        self.assertIn("hygiene:task:teeth", dict(page.context["form"].fields["activity"].choices))
        self.assertEqual(self.schedule_state(), before)
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302)
        return CareCadence.objects.get(room=self.room), data

    def schedule_state(self):
        return {model.__name__: list(model.objects.order_by("pk").values())
                for model in (CareCadence, Activity, Room, AuditEvent, NoticeDismissal)}

    def test_cadence_http_edit_preserves_records_and_rejects_stale_or_foreign_updates(self):
        record = self.make("hygiene", task="teeth")
        original_record = Activity.objects.values().get(pk=record.pk)
        cadence, data = self.create_cadence()
        listing = reverse("cadence_list", args=[self.room.pk])
        page = self.client.get(listing)
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context["cadences"][0]["next_due"], cadence.first_due)
        url = reverse("cadence_edit", args=[self.room.pk, cadence.pk])
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context["form"]["version"].value(), 1)
        revised = {**data, "title": "간격 수정 확인", "interval": "3", "version": "1",
                   "first_due": (services.local_date(self.room) + timedelta(days=4)).isoformat()}
        response = self.client.post(url, revised)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, listing)
        cadence.refresh_from_db()
        self.assertEqual((cadence.version, cadence.interval, cadence.unit), (2, 3, "days"))
        self.assertEqual(cadence.first_due.isoformat(), revised["first_due"])
        self.assertEqual(Activity.objects.values().get(pk=record.pk), original_record)
        state = self.schedule_state()
        self.assertEqual(self.client.post(url, revised).status_code, 409)
        for actor in (self.member, self.guest):
            self.assertEqual(self.client_for(actor).post(url, {**revised, "version": "2"}).status_code, 403)
        foreign = self.client_for(self.other_room.members.get(role="owner"))
        self.assertEqual(foreign.post(url, revised).status_code, 404)
        self.assertEqual(self.client.get(reverse("cadence_edit", args=[self.other_room.pk, cadence.pk])).status_code, 404)
        self.assertEqual(self.schedule_state(), state)
        shown = self.client.get(listing)
        self.assertEqual(shown.context["cadences"][0]["next_due"], cadence.first_due)

    def test_cadence_edit_failure_rolls_back_and_same_form_can_retry(self):
        cadence, data = self.create_cadence()
        url = reverse("cadence_edit", args=[self.room.pk, cadence.pk])
        revised = {**data, "title": "재시도 알림", "interval": "2", "version": "1"}
        before = self.schedule_state()
        with patch("care.services.cadences.services.bump", side_effect=OperationalError("Synthetic write interruption")):
            response = self.client.post(url, revised)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(b"Synthetic write interruption", response.content)
        self.assertEqual(response.context["form"]["title"].value(), revised["title"])
        self.assertEqual(self.schedule_state(), before)
        self.assertEqual(self.client.post(url, revised).status_code, 302)
        cadence.refresh_from_db()
        self.assertEqual((cadence.version, cadence.interval, cadence.title), (2, 2, revised["title"]))
        self.assertEqual(AuditEvent.objects.filter(room=self.room, action="cadence.updated").count(), 1)

    def test_notice_http_dismissal_is_personal_idempotent_and_keeps_the_schedule(self):
        cadence, _ = self.create_cadence()
        today = reverse("today", args=[self.room.pk])
        notice = self.client.get(today).context["notices"][0]
        self.assertEqual(notice["stage"], "tomorrow")
        data = {"key": notice["key"], "stage": notice["stage"]}
        url = reverse("notice_dismiss", args=[self.room.pk])
        before_cadence = CareCadence.objects.values().get(pk=cadence.pk)
        before_records = list(Activity.objects.order_by("pk").values())
        for expected_changed in (True, False):
            response = self.client.post(url, data, content_type="application/json")
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.json()["ok"])
            self.assertIs(response.json()["changed"], expected_changed)
        owner_state = self.client.get(reverse("room_state", args=[self.room.pk]))
        peer_state = self.client_for(self.member).get(reverse("room_state", args=[self.room.pk]))
        self.assertEqual(owner_state["X-Petnote-Dismissal"], str(NoticeDismissal.objects.get(member=self.owner).pk))
        self.assertEqual(peer_state["X-Petnote-Dismissal"], "0")
        self.assertEqual(owner_state.json()["revision"], peer_state.json()["revision"])
        self.assertEqual(NoticeDismissal.objects.filter(member=self.owner).count(), 1)
        self.assertFalse(self.client.get(today).context["notices"])
        other_view = self.client_for(self.member).get(today)
        self.assertEqual(other_view.context["notices"][0]["key"], notice["key"])
        self.assertEqual(CareCadence.objects.values().get(pk=cadence.pk), before_cadence)
        self.assertEqual(list(Activity.objects.order_by("pk").values()), before_records)
        before = self.schedule_state()
        self.assertEqual(self.client.post(url, {**data, "stage": "due"}, content_type="application/json").status_code, 409)
        self.assertEqual(self.client.post(url, {"key": "unknown", "stage": "tomorrow"}, content_type="application/json").status_code, 409)
        self.assertEqual(self.schedule_state(), before)

    def test_notice_write_failure_preserves_visibility_and_can_retry(self):
        self.create_cadence()
        today = reverse("today", args=[self.room.pk])
        notice = self.client.get(today).context["notices"][0]
        data = {"key": notice["key"], "stage": notice["stage"]}
        url = reverse("notice_dismiss", args=[self.room.pk])
        before = self.schedule_state()
        original = NoticeDismissal.objects.get_or_create

        def fail_after_write(*args, **kwargs):
            original(*args, **kwargs)
            raise OperationalError("Synthetic write interruption")

        self.client.raise_request_exception = False
        with patch("care.services.schedule.NoticeDismissal.objects.get_or_create", side_effect=fail_after_write):
            response = self.client.post(url, data, content_type="application/json")
        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.json()["ok"])
        self.assertNotIn(b"Synthetic write interruption", response.content)
        self.assertEqual(self.schedule_state(), before)
        self.assertEqual(self.client.get(today).context["notices"][0]["key"], notice["key"])
        self.assertEqual(self.client.post(url, data, content_type="application/json").status_code, 200)
        self.assertEqual(NoticeDismissal.objects.filter(member=self.owner).count(), 1)

    def test_due_notice_shows_only_my_open_items_once_and_reports_the_actual_performer(self):
        day = services.local_date(self.room)
        form = RoutineForm({"name": "오전 급수", "at": "08:30", "weekdays": [str(i) for i in range(7)],
                            "modules": ["water", "walk"], "assignee": str(self.member.pk), "active": "on"},
                           room=self.room, visible_keys=["water", "walk"])
        self.assertTrue(form.is_valid(), form.errors)
        routine = services.save_routine(self.owner, form)
        route = reverse("api_v1:notices", args=[self.room.pk])
        def notices(actor):
            return self.client_for(actor).get(route).json()["data"]["notices"]
        [notice] = notices(self.member)
        self.assertEqual(notice["title"], routine.name)
        self.assertEqual(notice["resource_type"], "routine")
        self.assertEqual(notices(self.owner), [])
        item = routine.items.get(module="water")
        activity = self.make("water", member=self.admin, kind="replace")
        services.link_activity(self.admin, item.pk, day, activity.pk)
        self.assertEqual(notices(self.member), [dict(notice, module="walk")])
        remaining = routine.items.get(module="walk")
        from care.models import RoutineRun
        RoutineRun.objects.create(item=remaining, date=day, skipped_at=timezone.now())
        self.assertEqual(notices(self.member), [])
        data = self.client_for(self.member).get(reverse("api_v1:routine-schedule", args=[self.room.pk])).json()["data"]
        done = next(row for row in data["items"] if row["done"])
        self.assertEqual(done["assignee"], self.member.display_name)
        self.assertEqual(done["performed_by"], self.admin.display_name)
        self.assertTrue(done["performed_at"])
        activity.payload["_provenance"] = {"source": "manual", "time_basis": "scheduled"}
        activity.save(update_fields=["payload"])
        rows = schedule.opportunities(self.owner, day, day)
        self.assertIsNone(next(row for row in rows if row["done"])["performed_at"])

    def test_low_stock_notice_respects_privacy_estimates_and_recurring_shortages(self):
        now = timezone.now()
        def stock(minute, quantity, **extra):
            return Activity.objects.create(room=self.room, author=self.owner, module="inventory", status="done",
                occurred_at=now-timedelta(minutes=minute),
                payload={"item": "물품", "movement": "set", "quantity": quantity, "unit": "piece", **extra})
        stock(5, 0, minimum=1)
        [first] = schedule.notices(self.member)
        self.assertEqual(first["stage"], "low")
        schedule.dismiss(self.member, first["key"], first["stage"])
        self.assertEqual(schedule.notices(self.member), [])
        stock(4, 8)
        self.assertEqual(schedule.notices(self.owner), [])
        stock(3, 1, _provenance={"source": "automatic"})
        [second] = schedule.notices(self.member)
        self.assertNotEqual(first["key"], second["key"])
        self.assertIn("예상", second["timing"])
        Activity.objects.create(room=self.room, author=self.owner, module="medication", status="done",
            occurred_at=now-timedelta(minutes=2), payload={"_stock": {"item": "물품", "unit": "piece", "quantity": "1"}})
        self.assertEqual(schedule.notices(self.member), [])
        [private] = schedule.notices(self.owner)
        self.assertEqual(private["title"], "물품")
        self.owner.notices_enabled = False
        self.assertEqual(schedule.notices(self.owner), [])

    def test_state_poll_identifies_current_role_sensitive_scope_and_revocation(self):
        url = reverse("room_state", args=[self.room.pk])
        visitor = self.client_for(self.admin)
        before = visitor.get(url)
        self.assertEqual(before["X-Petnote-Access"], self.admin.navigation_context)
        services.change_member(self.owner, self.admin.pk, "demote")
        demoted = visitor.get(url)
        self.assertNotEqual(before["X-Petnote-Access"], demoted["X-Petnote-Access"])
        Room.objects.filter(pk=self.room.pk).update(guest_sensitive=True)
        self.assertNotEqual(demoted["X-Petnote-Access"], visitor.get(url)["X-Petnote-Access"])
        services.change_member(self.owner, self.admin.pk, "remove")
        self.assertEqual(visitor.get(url).status_code, 404)

    def test_unconfigured_minimums_do_not_load_inventory_history(self):
        from care.inventory import supplies
        now = timezone.now()
        Activity.objects.bulk_create([
            Activity(room=self.room, author=self.owner, module="inventory", status="done", occurred_at=now,
                     payload={"item": "재고", "movement": "in", "quantity": 1, "unit": "piece", **extra})
            for extra in [{}, {"minimum": None}, {"minimum": ""}] * 400
        ])
        with patch.object(supplies, "_visible_stock_ledger", side_effect=AssertionError("unexpected ledger read")):
            self.assertEqual(supplies.low_stock_items(self.member), [])

    def test_inventory_tile_and_notice_share_one_scoped_ledger_per_request(self):
        from care.inventory import supplies
        from care.reporting.stats import get_statistics

        self.make("inventory", item="일상 물품", movement="in", unit="piece", quantity="4", minimum="4")
        self.owner.room._care_read_cache = {}
        day = services.local_date(self.room)
        with patch.object(supplies, "_visible_stock_ledger", wraps=supplies._visible_stock_ledger) as load:
            tile = get_statistics(self.owner.room, "inventory", day, day, member=self.owner, for_tile=True)
            [notice] = schedule.notices(self.owner)
            self.assertEqual(load.call_count, 1)
        self.assertTrue(tile["has_data"])
        self.assertEqual(notice["title"], "일상 물품")

    def test_checking_previous_receipt_never_executes_or_discloses_another_guardians_action(self):
        from care.models import ActionReceipt
        url = reverse("record_action", args=[self.room.pk])
        original = {"token": str(uuid4()), "operation": "quick", "module": "water",
                    "fields": {"note": "이전 버전에서 입력한 메모"}}
        self.assertEqual(self.client.post(url, original, content_type="application/json").status_code, 200)
        check = {k: original[k] for k in ("token", "operation", "module")}
        check["check_saved"] = True
        before = self.schedule_state()
        receipts = list(ActionReceipt.objects.values())
        for actor, request, expected in (
            (self.owner, check, True), (self.member, check, False),
            (self.owner, dict(check, token=str(uuid4())), False),
            (self.owner, dict(check, module="meal"), False),
            (self.owner, dict(check, operation="start"), False),
        ):
            response = self.client_for(actor).post(url, request, content_type="application/json")
            self.assertEqual(response.json(), {"ok": True, "saved": expected})
        foreign = reverse("record_action", args=[self.other_room.pk])
        self.assertFalse(self.client_for(self.other_room.members.get(role="owner")).post(
            foreign, check, content_type="application/json").json()["saved"])
        self.assertEqual(self.schedule_state(), before)
        self.assertEqual(list(ActionReceipt.objects.values()), receipts)

    def test_linked_withheld_medication_is_skipped_and_keeps_the_record_link(self):
        day = services.local_date(self.room)
        routine = self.routine(modules=("medication",))
        item = routine.items.get()
        activity = self.make("medication", result="skipped")
        services.link_activity(self.owner, item.pk, day, activity.pk)
        [entry] = schedule.opportunities(self.owner, day, day)
        self.assertTrue(entry["skipped"])
        self.assertFalse(entry["done"])
        self.assertEqual((entry["performed_by"], entry["performed_at"]), ("", None))
        self.assertEqual(entry["record_url"], reverse("record_detail", args=[self.room.pk, activity.pk]))
        summary = schedule.completion_summary(self.owner, day, day)
        self.assertEqual((summary["done"], summary["skipped"], summary["unrecorded"]), (0, 1, 0))

    def test_today_expires_at_an_open_slot_then_at_midnight_in_the_space_timezone(self):
        self.room.timezone = "America/New_York"
        self.room.save(update_fields=["timezone"])
        zone = ZoneInfo(self.room.timezone)
        day = datetime(2026, 11, 1, 1, 15, tzinfo=zone).date()
        first = datetime.combine(day, time(1, 15), zone)
        with patch("django.utils.timezone.now", return_value=first):
            form = RoutineForm({"name": "확인할 일정", "at": "01:30", "weekdays": [str(i) for i in range(7)],
                                "modules": ["water"], "assignee": str(self.owner.pk), "active": "on"},
                               room=self.room, visible_keys=["water"])
            self.assertTrue(form.is_valid(), form.errors)
            services.save_routine(self.owner, form)
            page = self.client.get(reverse("today", args=[self.room.pk]))
            deadline = datetime.combine(day, time(1, 30), zone)
            self.assertContains(page, f'data-schedule-until="{int(deadline.timestamp())}"')
            self.assertEqual(page.context["notices"], [])
        with patch("django.utils.timezone.now", return_value=datetime.combine(day, time(2), zone)):
            page = self.client.get(reverse("today", args=[self.room.pk]))
            self.assertEqual([n["kind"] for n in page.context["notices"]], ["내 담당 루틴"])
            midnight = datetime.combine(day + timedelta(days=1), time.min, zone)
            self.assertContains(page, f'data-schedule-until="{int(midnight.timestamp())}"')
