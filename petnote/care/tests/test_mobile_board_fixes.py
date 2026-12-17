"""Item-card today list, header account menu and the item library sheet on phones."""
import json
import re
import uuid
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from care import services

from .test_functional import CareCase

STATIC = Path(settings.BASE_DIR) / "static" / "care"
MOBILE = {"layout": "mobile"}


class TodayRecordListTests(CareCase):
    def at(self, moment):
        return timezone.localtime(moment).strftime("%Y-%m-%dT%H:%M")

    def test_board_cards_offer_a_today_list_bound_to_the_room_day(self):
        response = self.client.get(reverse("modules", args=[self.room.pk]), MOBILE)
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        board = re.search(r'<div class="module-clusters" data-today-records ([^>]*)>', html)
        self.assertIsNotNone(board)
        self.assertIn(f'data-records-api="{reverse("api_v1:records", args=[self.room.pk])}"', board.group(1))
        self.assertIn(f'data-today="{services.local_date(self.room).isoformat()}"', board.group(1))
        self.assertIn('data-timezone="Asia/Seoul"', board.group(1))
        keys = re.findall(r'data-today-log="([^"]+)"', html)
        self.assertIn("meal", keys)
        self.assertEqual(len(keys), len(set(keys)))
        for key in keys:
            self.assertIn(f'aria-controls="today-log-{key}"', html)
            self.assertIn(f'id="today-log-{key}" data-today-log-panel="{key}"', html)
        self.assertContains(response, "care/workspace/today-records.js")

    def test_merged_cards_include_historical_keys_for_todays_list(self):
        page = self.client.get(reverse("modules", args=[self.room.pk]), MOBILE)
        self.assertContains(page, 'data-today-log="hygiene" data-today-aliases="grooming"')
        self.assertContains(page, 'data-today-log="observation" data-today-aliases="reproduction"')
        self.assertNotContains(page, 'data-today-log="meal" data-today-aliases')
        script = (STATIC / "workspace" / "today-records.js").read_text(encoding="utf-8")
        self.assertIn("query.append('module', alias)", script)

    def test_list_query_returns_only_this_cards_records_of_today(self):
        now = timezone.now()
        mine = self.make("meal", occurred_at=self.at(now - timedelta(hours=3)))
        later = self.make("meal", occurred_at=self.at(now - timedelta(hours=1)))
        self.make("meal", occurred_at=self.at(now - timedelta(days=1)))
        self.make("treat", occurred_at=self.at(now - timedelta(hours=2)))
        dropped = self.make("meal", occurred_at=self.at(now - timedelta(hours=2)))
        services.cancel_activity(self.owner, dropped.pk, dropped.version, "테스트 취소")
        today = services.local_date(self.room).isoformat()
        url = reverse("api_v1:records", args=[self.room.pk])
        response = self.client.get(url, {"module": "meal", "start": today, "end": today, "limit": "100"})
        self.assertEqual(response.status_code, 200)
        rows = response.json()["data"]["records"]
        self.assertEqual({row["id"] for row in rows}, {str(mine.pk), str(later.pk)})
        self.assertTrue(all(row["module"] == "meal" and row["can_edit"] for row in rows))
        self.assertTrue(all(row["summary"] for row in rows))

    def test_delete_from_the_list_cancels_with_the_page_csrf_token(self):
        row = self.make("meal")
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner_user)
        page = client.get(reverse("modules", args=[self.room.pk]), MOBILE).content.decode()
        token = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', page).group(1)
        listed = client.get(reverse("api_v1:records", args=[self.room.pk]), {"module": "meal"}).json()["data"]["records"]
        target = next(item for item in listed if item["id"] == str(row.pk))
        body = {"request_token": str(uuid.uuid4()), "version": target["version"], "reason": "오늘 기록 목록에서 삭제"}
        response = client.post(target["url"] + "cancel/", json.dumps(body), content_type="application/json",
                               HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 200, response.content[:400])
        row.refresh_from_db()
        self.assertTrue(row.voided)
        self.assertEqual(row.void_reason, "오늘 기록 목록에서 삭제")

    def test_delete_is_offered_only_where_the_member_may_cancel(self):
        # Members may cancel their own records; the owner and admins may cancel any record.
        theirs = self.make("meal", member=self.member)
        others = self.make("meal")
        today = services.local_date(self.room).isoformat()
        query = {"module": "meal", "start": today, "end": today}
        url = reverse("api_v1:records", args=[self.room.pk])
        for viewer, expected in ((self.member, {theirs.pk: True, others.pk: False}),
                                 (self.admin, {theirs.pk: True, others.pk: True})):
            with self.subTest(viewer=viewer.display_name):
                listed = {item["id"]: item["can_edit"] for item in self.client_for(viewer).get(url, query).json()["data"]["records"]}
                self.assertEqual(listed, {str(key): value for key, value in expected.items()})

    def test_list_script_only_offers_delete_for_editable_records(self):
        script = (STATIC / "workspace" / "today-records.js").read_text(encoding="utf-8")
        self.assertIn("if (record.can_edit)", script)
        self.assertIn("+ 'cancel/'", script)
        self.assertIn("confirm(", script)


class AccountMenuTests(CareCase):
    def menu(self, response):
        html = response.content.decode()
        found = re.search(r'<details class="pn-account" data-account-menu>(.*?)</details>', html, re.DOTALL)
        self.assertIsNotNone(found, "header account menu is missing")
        return found.group(1)

    def test_avatar_opens_account_menu_instead_of_jumping_to_members(self):
        self.owner_user.email = "owner@example.test"
        self.owner_user.save(update_fields=["email"])
        response = self.client.get(reverse("today", args=[self.room.pk]), MOBILE)
        self.assertNotContains(response, '<a class="pn-carers"')
        menu = self.menu(response)
        self.assertIn('<summary class="pn-carers"', menu)
        self.assertIn(self.owner.display_name, menu)
        self.assertIn("owner@example.test", menu)
        for name, label in (("members", "구성원 관리"), ("room_settings", "반려동물 관리"), ("preferences", "설정")):
            self.assertIn(f'<a href="{reverse(name, args=[self.room.pk])}">{label}</a>', menu)
        self.assertIn(f'action="{reverse("logout")}"', menu)
        self.assertIn(">로그아웃</button>", menu)

    def test_same_menu_on_every_room_screen(self):
        for name in ("today", "modules", "members", "room_settings", "preferences", "routines"):
            with self.subTest(page=name):
                response = self.client.get(reverse(name, args=[self.room.pk]), MOBILE)
                self.assertEqual(response.status_code, 200)
                self.assertIn(">로그아웃</button>", self.menu(response))

    def test_member_without_account_can_still_sign_out(self):
        response = self.client_for(self.guest).get(reverse("today", args=[self.room.pk]), MOBILE)
        menu = self.menu(response)
        self.assertIn("게스트", menu)
        self.assertIn("계정 없이 참여 중", menu)
        self.assertIn(">로그아웃</button>", menu)

    def test_signed_in_screen_without_a_pet_uses_the_same_place(self):
        response = self.client.get(reverse("room_new"), MOBILE)
        self.assertEqual(response.status_code, 200)
        menu = self.menu(response)
        self.assertIn(self.owner_user.first_name, menu)
        self.assertNotIn(self.owner_user.username, menu)
        self.assertIn(f'<a href="{reverse("home")}">반려동물 관리</a>', menu)
        self.assertIn(">로그아웃</button>", menu)

    def test_signing_out_from_the_menu_ends_the_session(self):
        response = self.client.post(reverse("logout"))
        self.assertRedirects(response, reverse("home"), fetch_redirect_response=False)
        self.assertNotIn("_auth_user_id", self.client.session)


class LibrarySheetFocusTests(CareCase):
    def test_opening_the_sheet_does_not_focus_the_search_field(self):
        response = self.client.get(reverse("module_settings", args=[self.room.pk]), MOBILE)
        self.assertContains(response, '<h2 id="library-title" tabindex="-1">')
        self.assertNotContains(response, "autofocus")
        script = (STATIC / "workspace" / "studio.js").read_text(encoding="utf-8")
        self.assertNotIn("$('#catalog-search', library)?.focus", script)
        self.assertIn("$('#library-title', library)?.focus", script)
