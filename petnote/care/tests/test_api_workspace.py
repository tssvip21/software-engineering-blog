"""Keep the first-run UI, permissions and room lifecycle usable from JSON alone."""
import uuid
from urllib.parse import parse_qs, urlsplit
from datetime import datetime, timedelta, timezone as datetime_timezone
from decimal import Decimal
from unittest.mock import patch

from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from care import services
from care.breeds import picker_data
from care.models import ActionReceipt, Activity, AuditEvent, Invitation, ModuleConfigVersion, NoticeDismissal, Product, RecordPreset, Room
from care.modules import SELECTABLE_MODULES
from care.tests.test_functional import CareCase


def url(name, *args):
    return reverse("api_v1:" + name, args=args)


def post(client, route, value, **headers):
    return client.post(route, value, content_type="application/json", **headers)


class WorkspaceApiTests(CareCase):
    def test_bootstrap_discovery_cookie_csrf_and_private_errors(self):
        browser = Client(enforce_csrf_checks=True)
        res = browser.get(url("index"))
        routes = {r["name"]: r for r in res.json()["data"]["routes"]}
        self.assertIn("POST", routes["records"]["methods"])
        self.assertIn("GET", routes["statistics"]["methods"])
        self.assertIn("no-store", res["Cache-Control"])
        self.assertEqual(browser.head(url("session")).content, b"")
        self.assertEqual(browser.get(url("rooms")).json()["data"]["rooms"], [])
        private = browser.get(url("room", self.room.pk))
        self.assertEqual(private.json()["error"]["code"], "authentication_required")
        self.assertIn(private.json()["error"]["message"].encode("utf-8"), private.content)
        self.assertEqual(browser.get("/api/v1/unknown/").status_code, 404)
        self.assertEqual(browser.get(url("logout")).headers["Allow"], "POST")
        session = browser.get(url("session")).json()["data"]
        self.assertEqual(session["identity"], "anonymous")
        self.assertEqual(post(browser, url("logout"), {}).json()["error"]["code"], "csrf_failed")
        headers = {"HTTP_X_CSRFTOKEN": session["csrf_token"]}
        self.assertEqual(post(browser, url("logout"), {}, **headers).status_code, 200)
        browser.force_login(self.owner_user)
        current = browser.get(url("session")).json()["data"]
        self.assertTrue(current["can_register"])
        path = url("preferences", self.room.pk)
        self.assertEqual(browser.post(path, {"whatever": 1}, HTTP_X_CSRFTOKEN=current["csrf_token"]).status_code, 415)
        self.assertEqual(browser.post(path, "[]", content_type="application/json",
                                     HTTP_X_CSRFTOKEN=current["csrf_token"]).status_code, 400)

    @override_settings(GOOGLE_CONFIGURED=True, DEMO_MODE=False, GOOGLE_CLIENT_ID="synthetic-oauth-client",
                       GOOGLE_REDIRECT_URI="https://testserver/auth/google/callback/")
    def test_independent_login_form_bootstraps_oauth_and_handles_cancellation(self):
        browser = Client(enforce_csrf_checks=True)
        session = browser.get(url("session")).json()["data"]
        form = session["login_form"]
        self.assertTrue(form["available"])
        self.assertEqual(form["method"], "POST")
        self.assertEqual(form["action"], session["login_url"])
        self.assertEqual(browser.get(form["action"]).status_code, 405)
        self.assertEqual(browser.post(form["action"]).status_code, 403)
        started = browser.post(form["action"], {form["csrf_field"]: session["csrf_token"]})
        self.assertEqual(started.status_code, 302)
        destination = urlsplit(started["Location"])
        self.assertEqual(destination.hostname, "accounts.google.com")
        fields = parse_qs(destination.query)
        self.assertEqual(fields["code_challenge_method"], ["S256"])
        cancelled = browser.get(reverse("google_callback"), {"error": "access_denied", "state": fields["state"][0]})
        self.assertRedirects(cancelled, reverse("home"), fetch_redirect_response=False)
        self.assertEqual(browser.get(url("session")).json()["data"]["identity"], "anonymous")
        browser.force_login(self.owner_user)
        self.assertFalse(browser.get(url("session")).json()["data"]["login_form"]["available"])

    def test_rate_limit_reports_the_actual_seconds_until_the_next_window(self):
        browser = Client()
        route = url("join-preview")
        now = datetime(2030, 1, 1, 0, 0, 37, tzinfo=datetime_timezone.utc)
        with patch("care.services.access.timezone.now", return_value=now):
            for _ in range(30):
                self.assertEqual(post(browser, route, {"token": ""}).status_code, 410)
            limited = post(browser, route, {"token": ""})
        self.assertEqual(limited.status_code, 429)
        self.assertEqual(limited.headers["Retry-After"], "23")
        self.assertEqual(limited.json()["error"]["code"], "rate_limited")
        with patch("care.services.access.timezone.now", return_value=now + timedelta(seconds=23)):
            allowed = post(browser, route, {"token": ""})
        self.assertEqual(allowed.status_code, 410)
        self.assertNotIn("Retry-After", allowed.headers)

    def test_new_client_can_register_korean_breeds_and_reopen_profile_by_links(self):
        for species, breed in (("dog", "dog-korean-jindo-dog"), ("cat", "cat-korean-shorthair")):
            with self.subTest(species=species):
                rows = self.client.get(url("breeds"), {"species": species}).json()["data"]
                self.assertIn(breed, {r["key"] for r in rows["breeds"]})
                self.assertTrue({"unknown", "mixed", "custom"} <= {r["value"] for r in rows["other_choices"]})
                schema = self.client.get(url("room-create-schema")).json()["data"]
                data = {row["name"]: row["initial"] for row in schema["fields"] if row["initial"] is not None}
                data.update(name="검증 동물", species=species, breed_key=breed, maturity="adult", sex="male", use_defaults=True)
                first = post(self.client, url("rooms"), data)
                self.assertEqual(first.status_code, 201, first.content)
                result = first.json()["data"]
                replay = post(self.client, url("rooms"), data)
                self.assertEqual(replay.status_code, 200)
                self.assertTrue(replay.json()["data"]["replayed"])
                self.assertEqual(replay.json()["data"]["id"], result["id"])
                pet = self.client.get(url("room", result["id"])).json()["data"]
                for route in ("profile", "preferences", "records", "members", "modules", "today", "statistics"):
                    response = self.client.get(pet["links"][route])
                    self.assertEqual(response.status_code, 200, route)
                    self.assertIn("data", response.json())
                profile = self.client.get(pet["links"]["profile"]).json()["data"]
                self.assertEqual(profile["values"]["breed_key"], breed)
        self.assertEqual(Room.objects.filter(owner=self.owner_user, name="검증 동물").count(), 2)

    def test_cross_room_and_guest_get_json_before_loading_models(self):
        private = self.make("medication")
        for name in ("room", "today", "profile", "members", "notices", "groups", "statistics", "records"):
            path = url(name, self.room.pk)
            response = self.client_for(self.other_room.members.get(role="owner")).get(path)
            self.assertEqual(response.json()["error"]["code"], "not_found", name)
        guest = self.client_for(self.guest)
        modules = guest.get(url("modules", self.room.pk)).json()["data"]
        self.assertFalse(modules["can_edit"])
        self.assertFalse(any(r["key"] == "medication" for r in modules["modules"]))
        self.assertNotIn("medication", {key for c in modules["categories"] for key in c["keys"]})
        self.assertNotIn(str(private.pk), guest.get(url("today", self.room.pk)).content.decode())
        self.assertTrue(all(row["read_only"] for row in guest.get(url("profile-schema", self.room.pk)).json()["data"]["fields"]))
        for name in ("invitations", "module-category"):
            args = [self.room.pk, "living"] if name == "module-category" else [self.room.pk]
            self.assertEqual(guest.get(url(name, *args)).status_code, 403)

    def test_dashboard_returns_typed_values_presets_actions_and_matching_schedule(self):
        self.make("water", kind="replace")
        self.make("drink", amount="240", unit="ml")
        self.make("training", skill="기다리기", attempts="4", successes="3", minutes="10")
        RecordPreset.objects.create(room=self.room, module="water", title="아침 물", is_default=True)
        self.routine(("water",))
        route = url("today", self.room.pk)
        initial = self.client.get(route).json()["data"]
        water = next(t for t in initial["modules"] if t["module"] == "water")
        self.assertTrue(water["value"]["display_value"])
        drink = next(t for t in initial["modules"] if t["module"] == "drink")
        self.assertEqual(drink["value"]["numeric_value"], 240)
        training = self.client.get(url("module-board-detail", self.room.pk, "training")).json()["data"]["modules"][0]
        ratio = next(item for item in training["secondary"] if item["ratio"])
        self.assertEqual(ratio["ratio"], {"numerator": 3, "denominator": 4})
        self.assertIsNone(ratio["numeric_value"])
        self.assertEqual(water["quick_action"]["presets"][0]["name"], "아침 물")
        self.assertEqual(initial["schedule"]["items"],
                         self.client.get(url("routine-schedule", self.room.pk)).json()["data"]["items"])
        action = {"token": str(uuid.uuid4()), "operation": "start", "module": "walk"}
        res = post(self.client, url("action", self.room.pk), action)
        self.assertEqual(res.status_code, 201, res.content)
        record = res.json()["data"]
        again = post(self.client, url("action", self.room.pk), action).json()["data"]
        self.assertTrue(again["replayed"])
        self.assertEqual(record["id"], again["id"])
        self.assertEqual(self.client.get(record["record_url"]).json()["data"]["record"]["status"], "active")
        ongoing = self.client.get(route).json()["data"]["ongoing"]
        self.assertIn(record["id"], [r["id"] for r in ongoing])
        action = {"token": str(uuid.uuid4()), "operation": "finish", "activity_id": record["id"], "version": record["version"],
                  "fields": {"minutes": 5}}
        activity = Activity.objects.get(pk=record["id"])
        # Timer duration comes from the clock, not the requested minute count.
        with patch.object(timezone, "now", return_value=activity.occurred_at + timedelta(milliseconds=10)):
            early = post(self.client, url("action", self.room.pk), action)
        self.assertEqual(early.status_code, 422, early.content)
        activity.refresh_from_db()
        self.assertEqual((activity.status, activity.version), ("active", record["version"]))
        finished = activity.occurred_at + timedelta(minutes=5)
        with patch.object(timezone, "now", return_value=finished):
            response = post(self.client, url("action", self.room.pk), action)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["data"]["status"], "done")
        activity.refresh_from_db()
        self.assertEqual(activity.ended_at, finished)
        self.assertEqual(Decimal(activity.payload["minutes"]), 5)

    def test_invite_issue_receipt_redacts_secret_and_last_seat_can_be_retried(self):
        route = url("invitations", self.room.pk)
        values = {"hours": 24, "max_uses": 1, "request_token": str(uuid.uuid4())}
        issued = post(self.client, route, values).json()["data"]
        token = issued["invite_url"].rsplit("#", 1)[-1]
        self.assertGreater(len(token), 30)
        again = post(self.client, route, values).json()["data"]
        self.assertEqual(again["id"], issued["id"])
        self.assertIsNone(again["invite_url"])
        self.assertNotIn(token, self.client.get(route).content.decode())
        self.assertNotIn(token, str(ActionReceipt.objects.get(token=values["request_token"]).result))
        self.assertEqual(post(self.client, route, {**values, "max_uses": 3}).status_code, 409)
        newcomer = Client()
        body = {"token": token, "agree": True, "display_name": "초대 구성원"}
        joined = post(newcomer, url("join"), body)
        self.assertEqual(joined.status_code, 200)
        again = post(newcomer, url("join"), body)
        self.assertEqual(again.json(), joined.json())
        self.assertEqual(Invitation.objects.get(pk=issued["id"]).uses, 1)
        self.assertEqual(post(Client(), url("join"), body).status_code, 410)
        self.assertEqual(post(self.client, url("invitation-revoke", self.room.pk, issued["id"]), {}).status_code, 200)
        self.assertEqual(post(newcomer, url("join"), body).status_code, 410)
        self.assertEqual(newcomer.get(url("room", self.room.pk)).status_code, 200)

    def test_merged_identity_consumes_guest_key_and_preserves_dismissals(self):
        NoticeDismissal.objects.create(member=self.guest, notice_key="notice1", stage="due")
        NoticeDismissal.objects.create(member=self.member, notice_key="notice2", stage="due")
        NoticeDismissal.objects.create(member=self.member, notice_key="notice1", stage="due")
        old_client = self.client_for(self.guest)
        services.merge_guest_memberships(self.guest_key, self.member_user)
        services.merge_guest_memberships(self.guest_key, self.member_user)
        self.assertEqual(self.member.notice_dismissals.count(), 2)
        self.assertEqual(AuditEvent.objects.filter(room=self.room, action="member.account_linked").count(), 1)
        self.assertEqual(old_client.get(url("room", self.room.pk)).status_code, 404)

    def test_planned_stock_and_closed_notices_obey_current_sharing(self):
        now = timezone.now()
        base = dict(room=self.room, author=self.owner, module="inventory", occurred_at=now, status="planned")
        Product.objects.create(room=self.room, name="보호물품", category="medicine", stock_item="민감품목")
        private = Activity.objects.create(**base, payload={"item": "민감품목", "detail": "민감 알림"})
        shared = Activity.objects.create(**base, payload={"item": "공용품목", "detail": "공용 알림"})
        future = Activity.objects.create(**{**base, "occurred_at": now + timedelta(days=8)}, payload={"detail": "다음 주"})
        route = url("notices", self.room.pk)
        guest = self.client_for(self.guest)
        visible = guest.get(route).json()["data"]["notices"]
        self.assertEqual([r["resource_id"] for r in visible], [str(shared.pk)])
        owner_rows = self.client.get(route).json()["data"]["notices"]
        self.assertEqual({r["resource_id"] for r in owner_rows}, {str(shared.pk), str(private.pk)})
        self.assertNotIn(str(future.pk), str(owner_rows))
        closed = {k: visible[0][k] for k in ("key", "stage")}
        self.assertTrue(post(guest, url("dismiss-notice", self.room.pk), closed).json()["data"]["changed"])
        self.assertFalse(post(guest, url("dismiss-notice", self.room.pk), closed).json()["data"]["changed"])
        self.assertFalse(guest.get(route).json()["data"]["notices"])
        self.assertEqual(len(self.client.get(route).json()["data"]["notices"]), 2)

    def test_groups_modules_optimistic_lock_noop_and_nested_values(self):
        modules = self.client.get(url("modules", self.room.pk)).json()["data"]
        self.assertEqual({r["key"] for r in modules["modules"]}, set(SELECTABLE_MODULES))
        route = url("module-category", self.room.pk, "nutrition")
        configuration = self.client.get(route).json()["data"]
        selected = [r["key"] for r in configuration["items"] if r["selected"]]
        versions = ModuleConfigVersion.objects.filter(room=self.room).count()
        self.assertEqual(post(self.client, route, {"version": configuration["version"], "selected": selected}).status_code, 200)
        self.assertEqual(ModuleConfigVersion.objects.filter(room=self.room).count(), versions)
        route = url("groups", self.room.pk)
        value = {"version": 1, "groups": [{"name": "먹이", "keys": ["meal"]}]}
        committed = post(self.client, route, value).json()["data"]
        self.assertEqual(post(self.client, route, value).status_code, 409)
        self.assertEqual(post(self.client, route, committed).json()["data"], committed)
        invalid = {"version": modules["version"], "order": [[]], "pinned": [], "enabled": ["water"]}
        self.assertEqual(post(self.client, url("modules", self.room.pk), invalid).status_code, 422)

    def test_configuration_and_personal_role_changes_respect_limits_and_revocation(self):
        route = url("my-membership", self.room.pk)
        client = self.client_for(self.member)
        for invalid in ({"name": [], "notices_enabled": True}, {"name": "보호자", "notices_enabled": "false"}):
            self.assertEqual(post(client, route, invalid).status_code, 422)
        self.assertFalse(post(client, route, {"name": "함께 돌봄", "notices_enabled": False}).json()["data"]["notices_enabled"])
        role = url("member-role", self.room.pk, self.member.pk)
        self.assertEqual(post(client, role, {"action": "promote"}).status_code, 403)
        self.assertEqual(post(self.client, role, {"action": "promote"}).status_code, 200)
        self.assertTrue(client.get(url("room", self.room.pk)).json()["data"]["membership"]["can_manage"])
        self.assertEqual(post(self.client, role, {"action": "remove"}).status_code, 200)
        self.assertEqual(client.get(route).status_code, 404)
        with override_settings(PUBLIC_DEMO=True):
            self.assertEqual(post(self.client_for(self.admin), url("room-leave", self.room.pk), {}).status_code, 403)

    def test_other_species_can_use_free_text_without_dog_or_cat_options(self):
        data = self.client.get(url("breeds"), {"species": "reptile"}).json()["data"]
        self.assertTrue(data["accepts_subspecies"])
        self.assertEqual(data["breeds"], [])
        self.assertEqual(data["other_choices"], [])
        self.assertEqual(self.client.get(url("breeds"), {"species": "invalid"}).status_code, 422)

    def test_single_fields_and_permission_flags_reject_ambiguous_json(self):
        route = url("preferences", self.room.pk)
        info = self.client.get(route).json()["data"]["fields"]
        values = {field["name"]: field["initial"] for field in info}
        for invalid in ("미정", [False, True], 2):
            result = post(self.client, route, {**values, "guest_sensitive": invalid})
            self.assertEqual(result.status_code, 422)
            self.assertIn("guest_sensitive", result.json()["error"]["fields"])
        _, token = services.create_invitation(self.owner, 24, 1)
        newcomer = Client()
        for invalid in ("no", [False, True], 3):
            result = post(newcomer, url("join"), {"token": token, "display_name": "검사", "agree": invalid})
            self.assertEqual(result.status_code, 422)
        self.assertEqual(Invitation.objects.get(room=self.room).uses, 0)
        self.assertNotIn("petnote_layout", self.client.get(url("session"), {"layout": "mobile"}).cookies)

    def test_picker_isolated_across_callers(self):
        first = picker_data()
        first[0]["sizes"]["male"] = "modified"
        first[0]["aliases"].append("modified")
        new = picker_data()[0]
        self.assertNotIn("modified", [*new["aliases"], *new["sizes"].values()])
