from datetime import datetime, time, timedelta, timezone as utc
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.db import OperationalError
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from care import services
from care.models import Activity, CareCadence, Membership, Room, Routine, RoutineItem, RoutineVersion
from care.services import schedule
from care.services.notice_preferences import NOTICE_TYPES, preference_state
from care.tests.test_functional import CareCase


class CrossPetTests(CareCase):
    def add_routine(self, owner, day, at=time(1), name="급수"):
        routine = Routine.objects.create(room=owner.room, name=name, at=at, weekdays=list(range(7)),
                                         assignee=owner, start_date=day - timedelta(days=1))
        item = RoutineItem.objects.create(routine=routine, module="water")
        RoutineVersion.objects.create(routine=routine, effective_on=routine.start_date,
                                     snapshot=services.routine_snapshot(routine))
        return item

    def test_all_four_types_close_reopen_master_and_isolation(self):
        day = services.local_date(self.room)
        self.add_routine(self.owner, day)
        CareCadence.objects.create(room=self.room, module="hygiene", title="양치 주기", interval=3,
                                   unit="days", first_due=day)
        self.make("inventory", item="공용 물품", movement="in", unit="piece", quantity="1", minimum="2")
        self.make("veterinary", status="planned", detail="진료 예정")
        route = reverse("notice_preferences", args=[self.room.pk])
        summary = reverse("crosspet_today")
        feed = reverse("api_v1:notices", args=[self.room.pk])
        before = schedule.notices(self.owner)
        self.assertEqual({n["resource_type"] for n in before}, set(NOTICE_TYPES))
        for wanted in NOTICE_TYPES:
            self.owner.refresh_from_db()
            result = self.client.post(route, {"previous": preference_state(self.owner), "enabled": "on", "types": [wanted]})
            self.assertEqual(result.status_code, 302)
            notices = self.client.get(feed).json()["data"]["notices"]
            self.assertEqual([row["resource_type"] for row in notices], [wanted])
            card = self.client.get(summary).context["cards"][0]
            self.assertEqual(card["alert_count"], 1)
            notice = card["alerts"][0]
            target = self.client.get(notice["url"], follow=True)
            self.assertEqual(target.status_code, 200)
            if "#" in notice["target_url"]:
                self.assertContains(target, 'id="' + notice["target_url"].partition("#")[2] + '"')
            else:
                self.assertEqual(target.request["PATH_INFO"], notice["target_url"])
        self.owner.refresh_from_db()
        all_enabled = {"previous": preference_state(self.owner), "enabled": "on", "types": list(NOTICE_TYPES)}
        self.assertEqual(self.client.post(route, all_enabled).status_code, 302)
        self.owner.refresh_from_db()
        body = {"previous": preference_state(self.owner), "types": ["routine", "stock"]}
        self.assertEqual(self.client.post(route, body).status_code, 302)
        self.assertEqual(self.client.get(feed).json()["data"]["notices"], [])
        self.assertEqual(self.client.post(route, all_enabled).status_code, 409)
        self.assertEqual(self.client.post(route, body).status_code, 302)
        self.owner.refresh_from_db()
        self.assertEqual(set(self.owner.muted_notice_types), {"record", "cadence"})
        self.assertEqual(self.client.post(route, {**body, "previous": preference_state(self.owner), "enabled": "on"}).status_code, 302)
        before_close = self.client.get(summary).context["cards"][0]["alerts"]
        self.assertEqual({n["resource_type"] for n in before_close}, {"routine", "stock"})
        stock = next(n for n in before_close if n["resource_type"] == "stock")
        schedule.dismiss(self.owner, stock["key"], stock["stage"])
        stale = self.client.get(stock["url"], follow=True)
        self.assertContains(stale, "이 알림이 바뀌었거나 종료됐어요.")
        self.assertEqual(self.client.get(summary).context["cards"][0]["alert_count"], 1)
        self.assertEqual(self.client_for(self.admin).get(summary).context["cards"][0]["alert_count"], 3)
        self.assertEqual(self.client_for(self.guest).get(summary).status_code, 403)

    def test_permissions_pages_dst_dates_and_record_targets(self):
        anchor = datetime(2026, 11, 1, 6, 15, tzinfo=utc.utc)
        Membership.objects.create(room=self.other_room, user=self.owner_user, role="guest", display_name="참여자")
        self.other_room.timezone = "America/Los_Angeles"
        self.other_room.save(update_fields=["timezone"])
        self.other_room.module_settings.update(enabled=True)
        western = self.other_room.members.get(role="owner")
        east_item = self.add_routine(self.owner, anchor.astimezone(ZoneInfo(self.room.timezone)).date(), time(1))
        west_item = self.add_routine(western, anchor.astimezone(ZoneInfo(self.other_room.timezone)).date(), time(19))
        at = anchor - timedelta(hours=1)
        for room, actor, key in ((self.room, self.owner, "walk"), (self.other_room, western, "medication")):
            Activity.objects.create(room=room, author=actor, module=key, status="active", occurred_at=at)
        for name, archived, active in [("보관됨", True, True), ("나감", False, False)]:
            room = Room.objects.create(owner=self.outsider_user, name=name, species="dog", archived_at=at if archived else None)
            Membership.objects.create(room=room, user=self.owner_user, role="guest", display_name="합성", active=active)
        with patch("django.utils.timezone.now", return_value=anchor):
            page = self.client.get(reverse("crosspet_today"))
            cards = {row["member"].room_id: row for row in page.context["cards"]}
            self.assertEqual(set(cards), {self.room.pk, self.other_room.pk})
            self.assertEqual([cards[key]["ongoing_count"] for key in (self.room.pk, self.other_room.pk)], [1, 0])
            self.assertEqual(cards[self.room.pk]["day"] - cards[self.other_room.pk]["day"], timedelta(days=1))
            links = [row["url"] for row in page.context["pending"]]
            self.assertEqual(links, [reverse("routines", args=[self.room.pk]) + "#item-" + str(east_item.pk),
                                     reverse("routines", args=[self.other_room.pk]) + "#item-" + str(west_item.pk)])
            for extra in range(12):
                room = Room.objects.create(owner=self.owner_user, name=f"합성 {extra}", species="bird")
                Membership.objects.create(room=room, user=self.owner_user, role="owner", display_name="합성")
            first = self.client.get(reverse("crosspet_today"))
            self.assertEqual(len(first.context["cards"]), 4)
            self.assertEqual(first.context["page"].paginator.count, 14)
            state = self.client.get(reverse("crosspet_state") + "?page=4").json()["state"]
            self.assertEqual(len(state[2]), 2)
            Membership.objects.filter(room=self.other_room, user=self.owner_user).update(active=False)
            self.assertNotContains(self.client.get(reverse("crosspet_today")), self.other_room.name)
            self.assertEqual(self.client.get(reverse("notice_preferences", args=[self.other_room.pk])).status_code, 404)
            self.assertIn("no-store", first["Cache-Control"])

    def test_preview_counts_and_links_remain_scoped_with_more_than_three_active_records(self):
        Membership.objects.create(room=self.other_room, user=self.owner_user, role="guest", display_name="참여자")
        now = timezone.now() - timedelta(minutes=10)
        shown = []
        private = self.other_room.members.get(role="owner")
        for index in range(6):
            at = now + timedelta(seconds=index)
            shown.append(Activity.objects.create(room=self.room, author=self.owner, module="walk",
                                                 status="active", occurred_at=at))
            Activity.objects.create(room=self.other_room, author=private, module="medication",
                                    status="active", occurred_at=at)
        response = self.client.get(reverse("crosspet_today"))
        cards = {row["member"].room_id: row for row in response.context["cards"]}
        self.assertEqual(cards[self.room.pk]["ongoing_count"], 6)
        self.assertEqual([link["url"] for link in cards[self.room.pk]["ongoing"]],
                         [reverse("record_detail", args=[self.room.pk, record.pk]) for record in shown[:-4:-1]])
        self.assertEqual(cards[self.other_room.pk]["ongoing_count"], 0)
        self.assertEqual(cards[self.other_room.pk]["ongoing"], [])

    def test_bad_form_database_failure_no_cross_space_or_partial_save(self):
        url = reverse("notice_preferences", args=[self.room.pk])
        self.assertEqual(self.client.post(url, {"previous": "11111", "types": ["unknown"]}).status_code, 422)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.owner_user)
        self.assertEqual(csrf.post(url, {"previous": "11111"}).status_code, 403)
        self.assertEqual(self.client_for(self.other_room.members.get(role="owner")).get(url).status_code, 404)
        with patch("care.services.common.bump", side_effect=OperationalError("synthetic")):
            self.assertEqual(self.client.post(url, {"previous": "11111", "types": ["stock"]}).status_code, 503)
        self.owner.refresh_from_db()
        self.assertEqual(preference_state(self.owner), "11111")
        self.assertEqual(self.client.post(url, {"previous": "11111", "types": ["stock"]}).status_code, 302)

    def test_today_plans_survive_muted_notices_and_recent_origin_is_explicit(self):
        self.owner.notices_enabled = False
        self.owner.save(update_fields=["notices_enabled"])
        now = timezone.now()
        plan = Activity.objects.create(room=self.room, author=self.owner, module="hygiene", status="planned",
                                      occurred_at=now + timedelta(minutes=30), payload={"detail": "오늘 양치"})
        Activity.objects.create(room=self.room, author=self.owner, module="meal", status="done", occurred_at=now,
                                payload={"_provenance": {"source": "automatic", "time_basis": "scheduled"}})
        Activity.objects.create(room=self.room, author=self.owner, module="medication", status="done",
                                occurred_at=now - timedelta(minutes=1), payload={"result": "skipped"})
        response = self.client.get(reverse("crosspet_today"))
        self.assertContains(response, "오늘 양치")
        self.assertContains(response, reverse("record_detail", args=[self.room.pk, plan.pk]))
        self.assertContains(response, "자동 기록(확인 전)")
        self.assertContains(response, "미투약")
        self.assertEqual(response.context["cards"][0]["alert_count"], 0)
        plan.voided = True
        plan.save(update_fields=["voided"])
        self.assertNotContains(self.client.get(reverse("crosspet_today")), "오늘 양치")

    def test_previous_routine_occurrence_and_planned_revision_never_open_successor(self):
        day = services.local_date(self.room)
        self.add_routine(self.owner, day)
        record = self.make("veterinary", status="planned", detail="처음 예정")
        initial = {row["resource_type"]: row for row in schedule.notices(self.owner)}
        self.assertIn("key=", initial["routine"]["url"])
        Activity.objects.filter(pk=record.pk).update(version=2)
        for row in (initial["record"], dict(initial["routine"], url=initial["routine"]["url"].split("?")[0])):
            self.assertEqual(self.client.get(row["url"]).url, reverse("today", args=[self.room.pk]))
        tomorrow = timezone.now() + timedelta(days=1)
        with patch("django.utils.timezone.now", return_value=tomorrow):
            new = next(row for row in schedule.notices(self.owner) if row["resource_type"] == "routine")
            self.assertNotEqual(new["url"], initial["routine"]["url"])
            self.assertEqual(self.client.get(initial["routine"]["url"]).url, reverse("today", args=[self.room.pk]))
            self.assertIn("#item-", self.client.get(new["url"]).url)
