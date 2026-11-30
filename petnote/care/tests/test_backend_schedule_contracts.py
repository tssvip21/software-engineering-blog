"""HTTP schedule edits, personal notices, and recoverable transaction failures."""
from datetime import timedelta
from unittest.mock import patch

from django.db import OperationalError
from django.urls import reverse

from care import services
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
