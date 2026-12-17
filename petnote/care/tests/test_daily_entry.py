"""Daily care shortcuts use the displayed configuration and require observed values."""
import uuid
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.db import OperationalError
from django.urls import reverse

from care import services
from care.api.supplies import preset_info
from care.demo_fixtures import record_data
from care.models import Activity, RecordPreset, Room, Routine
from care.modules import DEFAULT_MODULES
from care.services import record_actions
from care.services.presets import snapshot

from .test_functional import CareCase


class DailyEntryTests(CareCase):
    def test_registration_retries_keep_token_and_settings_for_each_species(self):
        url = reverse("room_new")
        for species, defaults in DEFAULT_MODULES.items():
            self.client.logout()
            self.client.force_login(self.owner_user)
            for enabled in (False, True):
                data = {"name": "첫 돌봄", "species": species, "request_token": str(uuid.uuid4())}
                if enabled:
                    data["use_defaults"] = "on"
                with self.subTest(species=species, enabled=enabled):
                    with patch("care.services.profiles.register_pet", side_effect=OperationalError):
                        error = self.client.post(url, data)
                    self.assertEqual(error.status_code, 503)
                    self.assertEqual(error.context["form"]["request_token"].value(), data["request_token"])
                    first = self.client.post(url, data)
                    self.assertEqual(first.status_code, 302)
                    self.assertEqual(self.client.post(url, data).url, first.url)
                    room = Room.objects.get(pk=first.url.rstrip("/").split("/")[-1])
                    self.assertEqual(set(room.module_settings.filter(enabled=True).values_list("key", flat=True)),
                                     set(defaults) if enabled else set())
                    self.assertFalse(room.activities.exists())
                    self.assertFalse(room.routines.exists())

    def test_optional_routine_is_only_a_draft_and_respects_enabled_modules_and_roles(self):
        url = reverse("routine_new", args=[self.room.pk])
        self.assertFalse(self.client.get(url).context["form"]["modules"].value())
        for species, expected in {"dog":"walk", "cat":"toilet", "bird":"cleaning", "reptile":"environment",
                                  "amphibian":"environment", "other":"water"}.items():
            with self.subTest(species=species):
                Room.objects.filter(pk=self.room.pk).update(species=species)
                draft = self.client.get(url, {"suggested": 1}).context["form"]
                self.assertEqual(draft["modules"].value(), [expected])
                self.assertFalse(draft["at"].value())
                self.assertTrue(draft["name"].value())
        self.assertFalse(Routine.objects.filter(room=self.room).exists())
        self.assertFalse(Activity.objects.filter(room=self.room).exists())
        self.assertEqual(self.client_for(self.guest).get(url, {"suggested":1}).status_code, 403)
        self.room.module_settings.update(enabled=False)
        self.assertFalse(self.client.get(url, {"suggested":1}).context["form"]["modules"].value())

    def test_feeding_defaults_and_explicit_recent_amount(self):
        for module in ("meal", "treat"):
            url = reverse("record_entry", args=[self.room.pk, module])
            self.make(module, food_name="지난 먹이", quantity="17", consumed="3")
            self.assertEqual(str(self.client.get(url).context["form"]["quantity"].value()), "17")
            preset = RecordPreset.objects.create(room=self.room, module=module, title="기본 급여",
                active=True, is_default=True, data={"food_name":"기본 먹이", "quantity":"52", "unit":"g"})
            default_url = f"{url}?preset={preset.pk}"
            self.assertRedirects(self.client.get(url), default_url)
            for layout in ("desktop", "mobile"):
                board = self.client.get(reverse("today", args=[self.room.pk]), {"layout": layout})
                self.assertContains(board, f'href="{default_url}"')
            for headers in ({}, {"HTTP_X_TAILY_DIALOG":"1"}):
                response = self.client.get(default_url, **headers)
                self.assertContains(response, f'href="{url}?reuse=latest"')
                self.assertEqual(str(response.context["form"]["quantity"].value()), "52")
                recent = self.client.get(url, {"reuse":"latest"}, **headers).context["form"]
                self.assertEqual(str(recent["quantity"].value()), "17")
                self.assertFalse(recent["consumed"].value())
            self.assertEqual(self.room.activities.filter(module=module).count(), 1)

    def test_reuse_copies_offered_food_only_and_stays_inside_the_room_and_module(self):
        for module in ("meal", "treat"):
            record = self.make(module, food_name="테스트 먹이", quantity="42", consumed="17", note="지난 메모")
            url = reverse("record_entry", args=[self.room.pk, module])
            response = self.client.get(url, {"reuse": record.pk}, HTTP_X_TAILY_DIALOG="1")
            form = response.context["form"]
            self.assertEqual(str(form["quantity"].value()), "42")
            self.assertFalse(form["consumed"].value())
            self.assertFalse(form["note"].value())
            self.assertNotEqual(str(form["client_key"].value()), str(record.client_key))
            foreign = reverse("record_entry", args=[self.other_room.pk, module])
            self.assertEqual(self.client_for(self.other_room.members.get(role="owner")).get(foreign, {"reuse":record.pk}).status_code, 404)
            Activity.objects.filter(pk=record.pk).update(voided=True)
            self.assertEqual(self.client.get(url, {"reuse":record.pk}).status_code, 404)
            record.payload["_provenance"] = {"source": "automatic"}
            Activity.objects.filter(pk=record.pk).update(voided=False, payload=record.payload)
            self.assertEqual(self.client.get(url, {"reuse":record.pk}).status_code, 404)
        weight = self.make("weight")
        form = self.client.get(reverse("record_entry", args=[self.room.pk,"weight"]), {"reuse":weight.pk}).context["form"]
        self.assertFalse(form["weight"].value())

    def test_unusable_product_in_a_previous_offering_does_not_bind_another_product(self):
        meal = self.make("meal", product=str(self.product.pk), quantity="19")
        url = reverse("record_entry", args=[self.room.pk, "meal"])
        self.product.active = False
        self.product.save(update_fields=["active"])
        for value in (str(self.product.pk), "old-product-label"):
            meal.payload["product_id"] = value
            meal.save(update_fields=["payload"])
            response = self.client.get(url, {"reuse": meal.pk})
            self.assertEqual(response.status_code, 200)
            self.assertFalse(response.context["form"]["product"].value())
            self.assertEqual(str(response.context["form"]["quantity"].value()), "19")
            self.assertIn("제품", response.context["reuse_note"])

    def test_old_preset_cannot_fill_a_new_measurement_or_copy_its_author(self):
        for module, payload, field in (("meal", {"food_name":"먹이", "quantity":"10", "consumed":"7"}, "consumed"),
                                       ("water", {"kind":"measured", "amount":"35", "unit":"ml"}, "amount")):
            preset = RecordPreset.objects.create(room=self.room, module=module, title="과거 설정", active=True,
                                                 data={**payload, "performer":str(self.guest.pk)})
            url = reverse("record_entry", args=[self.room.pk, module])
            form = self.client.get(url, {"preset":preset.pk}).context["form"]
            self.assertFalse(form[field].value())
            for values in (snapshot(preset)["data"], preset_info(preset)["values"]):
                self.assertNotIn(field, values)
                self.assertNotIn("performer", values)
            self.assertEqual(str(form["performer"].value()), str(self.owner.pk))
            if module == "water":
                with self.assertRaises(ValidationError):
                    record_actions.perform(self.owner, {"operation":"quick", "module":module, "preset_id":str(preset.pk),
                                                        "token":str(uuid.uuid4())})
        self.assertFalse(self.room.activities.exists())

    def test_medication_default_opens_a_review_form_without_creating_a_record(self):
        preset = RecordPreset.objects.create(room=self.room, module="medication", active=True, is_default=True,
                                             title="약 확인", data={"routine_title": "약 확인", "result": "given"})
        module_url = reverse("module", args=[self.room.pk, "medication"])
        card = self.client.get(module_url).context["card"]
        self.assertFalse(card["instant"])
        self.assertTrue(card["review_preset"])
        for headers in ({}, {"HTTP_X_TAILY_DIALOG":"1"}):
            response = self.client.get(card["quick_url"], **headers)
            form = response.context["form"]
            self.assertEqual(form["routine_title"].value(), preset.title)
            self.assertFalse(form["dose"].value())
            self.assertEqual(form["result"].value(), "")
            self.assertInHTML('<option value="" selected>투약 여부 선택</option>', response.content.decode())
            data = record_data("medication", routine_title=preset.title, result="", preset_version=preset.version)
            rejected = self.client.post(card["quick_url"], data, **headers)
            self.assertEqual(rejected.status_code, 422)
            self.assertIn("result", rejected.context["form"].errors)
        for selection in ({"preset_id": str(preset.pk)}, {}):
            with self.assertRaises(ValidationError):
                record_actions.perform(self.owner, {"operation":"quick", "module":"medication", "token":str(uuid.uuid4()), **selection})
        self.assertFalse(self.room.activities.filter(module="medication").exists())
        self.assertEqual(self.client_for(self.guest).get(card["quick_url"]).status_code, 403)

    def test_lost_reply_after_later_edit_and_cancellation_uses_current_record(self):
        request = {"operation": "quick", "token": str(uuid.uuid4()), "module": "water", "preset_id": None}
        first = record_actions.perform(self.owner, request)
        row = Activity.objects.get(pk=first["id"])
        self.assertTrue(first["undo_allowed"])
        self.assertTrue(record_actions.perform(self.owner, request)["undo_allowed"])
        draft = self.form("water", instance=row, note="수정 메모")
        self.assertTrue(draft.is_valid(), draft.errors)
        services.save_activity(self.owner, "water", draft, row.pk)
        row.refresh_from_db()
        replay = record_actions.perform(self.owner, request)
        self.assertTrue(replay["replayed"])
        self.assertFalse(replay["changed"])
        self.assertFalse(replay["undo_allowed"])
        self.assertIn("변경", replay["message"])
        self.assertEqual(replay["version"], row.version)
        self.assertFalse(replay["cancelled"])
        services.cancel_activity(self.owner, row.pk, row.version, "중복 기록")
        row.refresh_from_db()
        replay = record_actions.perform(self.owner, request)
        self.assertIn("취소", replay["message"])
        self.assertTrue(replay["cancelled"])
        self.assertFalse(replay["undo_allowed"])
        self.assertEqual(replay["version"], row.version)
        self.assertEqual(row.revisions.count(), 3)
        self.assertEqual(Activity.objects.filter(room=self.room, module="water").count(), 1)

    def test_disabled_item_preserves_pending_draft_and_allows_retry_when_reenabled(self):
        setting = self.room.module_settings.filter(key="weight")
        for route in ("record_entry", "record_new"):
            for dialog in (False, True):
                with self.subTest(route=route, dialog=dialog):
                    url = reverse(route, args=[self.room.pk, "weight"])
                    headers = {"HTTP_X_TAILY_DIALOG": "1"} if dialog else {}
                    data = record_data("weight", note="작성 중인 내용")
                    setting.update(enabled=False)
                    self.assertEqual(self.client.get(url).status_code, 409)
                    blocked = self.client.post(url, data, **headers)
                    self.assertContains(blocked, "다시 켠 후", status_code=409)
                    if dialog:
                        self.assertEqual(blocked["X-Taily-Fragment"], "input-form")
                    for key in ("weight", "client_key", "note"):
                        self.assertEqual(blocked.context["form"][key].value(), data[key])
                    rows = Activity.objects.filter(room=self.room, client_key=data["client_key"])
                    self.assertFalse(rows.exists())
                    setting.update(enabled=True)
                    retry = self.client.post(url, data, **headers)
                    self.assertEqual(retry.status_code, 200 if dialog else 302)
                    self.assertEqual(rows.get().note, data["note"])

    def test_disabled_item_does_not_override_record_visibility(self):
        self.room.guest_sensitive = False
        self.room.save(update_fields=["guest_sensitive"])
        self.room.module_settings.filter(key="medication").update(enabled=False)
        client = self.client_for(self.guest)
        for route in ("record_entry", "record_new"):
            url = reverse(route, args=[self.room.pk, "medication"])
            response = client.post(url, record_data("medication"), HTTP_X_TAILY_DIALOG="1")
            self.assertEqual(response.status_code, 403)
            self.assertNotIn("X-Taily-Fragment", response)

    def test_form_replay_after_cancellation_shows_the_current_state(self):
        for route, headers in (("record_entry", {"HTTP_X_TAILY_DIALOG": "1"}),
                               ("record_new", {"HTTP_X_TAILY_DIALOG": "1"}),
                               ("quick_record", {"HTTP_X_TAILY_UI": "1"})):
            with self.subTest(route=route):
                url = reverse(route, args=[self.room.pk, "weight"])
                data = record_data("weight")
                created = self.client.post(url, data, **headers)
                self.assertEqual(created.status_code, 200)
                item = Activity.objects.get(pk=created.json()["id"])
                services.cancel_activity(self.owner, item.pk, item.version, "다른 창에서 취소")
                again = self.client.post(url, data, **headers)
                self.assertEqual(again.status_code, 200)
                self.assertIn("취소", again.json()["message"])
                self.assertFalse(again.json().get("undo_allowed", False))
                self.assertEqual(item.revisions.count(), 2)

    def test_displayed_water_replacement_keeps_its_meaning_if_default_changes(self):
        preset = RecordPreset.objects.create(room=self.room, module="water", active=True, is_default=True,
                                             title="물 보충", data={"kind":"refill", "unit":"ml"})
        request = {"operation":"quick", "token":str(uuid.uuid4()), "module":"water", "preset_id":None}
        first = record_actions.perform(self.owner, request)
        self.assertEqual(Activity.objects.get(pk=first["id"]).payload["kind"], "replace")
        self.assertTrue(record_actions.perform(self.owner, request)["replayed"])
        self.assertEqual(Activity.objects.filter(room=self.room, module="water").count(), 1)
        implicit = {k:v for k,v in request.items() if k != "preset_id"}
        implicit["token"] = str(uuid.uuid4())
        second = record_actions.perform(self.owner, implicit)
        self.assertEqual(Activity.objects.get(pk=second["id"]).payload["_preset"]["id"], str(preset.pk))

    def test_preset_form_refuses_stale_values_but_recognizes_a_saved_retry(self):
        preset = RecordPreset.objects.create(room=self.room, module="meal", title="작은 그릇", active=True,
                                             data={"food_name":"테스트 먹이", "quantity":"12", "unit":"g"})
        url = reverse("record_entry", args=[self.room.pk, "meal"]) + "?preset=" + str(preset.pk)
        form = self.client.get(url).context["form"]
        self.assertEqual(form["preset_version"].value(), 1)
        data = record_data("meal", food_name="테스트 먹이", quantity="12", preset_version="1")
        created = self.client.post(url, data, HTTP_X_TAILY_DIALOG="1")
        self.assertEqual(created.status_code, 200, created.content[:700])
        legacy_data = {k:v for k,v in data.items() if k != "preset_version"}
        unknown = self.client.post(url, {**legacy_data, "client_key":str(uuid.uuid4())}, HTTP_X_TAILY_DIALOG="1")
        self.assertEqual(unknown.status_code, 409)
        self.assertIn("다시 열어", str(unknown.context["form"].non_field_errors()))
        self.assertEqual(unknown.context["form"]["quantity"].value(), "12")
        RecordPreset.objects.filter(pk=preset.pk).update(version=2, active=False)
        saved = self.client.post(url, legacy_data, HTTP_X_TAILY_DIALOG="1")
        self.assertEqual(saved.json()["id"], created.json()["id"])
        self.assertFalse(saved.json()["created"])
        replay = self.client.post(url, data, HTTP_X_TAILY_DIALOG="1")
        self.assertEqual(replay.json()["id"], created.json()["id"])
        self.assertFalse(replay.json()["created"])
        conflict = self.client.post(url, {**data, "client_key":str(uuid.uuid4())}, HTTP_X_TAILY_DIALOG="1")
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.context["form"]["quantity"].value(), "12")
        self.assertEqual(Activity.objects.filter(room=self.room,module="meal").count(), 1)
