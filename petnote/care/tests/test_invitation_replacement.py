import hashlib
import secrets
import uuid
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import IntegrityError, OperationalError, close_old_connections, connection, connections, transaction
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from care import services
from care.forms import RecordForm, RoomForm
from care.models import Activity, Invitation, Membership
from care.services.memberships import active_invitations


class InvitationReplacementTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        user = get_user_model().objects.create_user(username="invitation_owner")
        form = RoomForm({"name": "초대 확인용 공간", "species": "dog", "timezone": "Asia/Seoul", "use_defaults": "on"})
        assert form.is_valid(), form.errors
        cls.room = services.create_room(user, form)
        cls.owner = cls.room.members.get(role="owner")
        cls.user = user

    def setUp(self):
        self.client.force_login(self.user)
        self.issue = reverse("invitation_create", args=[self.room.pk])
        self.index = reverse("members", args=[self.room.pk])
        self.api = reverse("api_v1:invitations", args=[self.room.pk])

    def fields(self, **extra):
        return {"hours": "24", "max_uses": "3", "request_token": str(uuid.uuid4()), **extra}

    def historical(self, **extra):
        raw = secrets.token_urlsafe(32)
        row = Invitation.objects.create(room=self.room, created_by=self.owner,
                                        token_hash=hashlib.sha256(raw.encode()).hexdigest(),
                                        **{"expires_at": timezone.now() + timedelta(days=1),
                                           "max_uses": 3, **extra})
        return row, raw

    def replace_fields(self, response):
        return response.context["invite_confirmation"]["values"]

    def test_web_first_cancel_and_replace_all_preserves_existing_participants(self):
        first = self.client.post(self.issue, self.fields())
        self.assertRedirects(first, self.index)
        self.assertNotContains(self.client.get(self.index), "기존 초대 링크가 있습니다.")
        current = Invitation.objects.get(room=self.room)
        self.assertTrue(current.issuance_slot)
        old_one, token = self.historical()
        old_two, token_two = self.historical()
        guest = Client()
        preview = guest.post(reverse("join_preview"), {"token": token})
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(guest.post(reverse("join_confirm"), {
            "token": token, "display_name": "참여 보호자", "agree": "on",
        }).status_code, 302)
        participant = Membership.objects.get(room=self.room, guest_key=guest.session["guest_identity"])
        record_data = {"module": "weight", "weight": "5.432", "unit": "kg",
                       "occurred_at": timezone.localtime(timezone.now() - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M"),
                       "client_key": str(uuid.uuid4()), "status": "done"}
        form = RecordForm(record_data, room=self.room, module="weight", member=participant)
        self.assertTrue(form.is_valid(), form.errors)
        activity, _ = services.save_activity(participant, "weight", form)
        prior_member = Membership.objects.values().get(pk=participant.pk)
        prior_activity = Activity.objects.values().get(pk=activity.pk)

        request = self.fields()
        prompt = self.client.post(self.issue, request)
        self.assertContains(prompt, "기존 초대 링크가 있습니다.", status_code=409)
        self.assertContains(prompt, "기존 링크를 끄고 새 초대 링크를 만들까요?", status_code=409)
        self.assertContains(prompt, "이미 참여한 구성원은 그대로 유지됩니다.", status_code=409)
        self.assertContains(prompt, "끄고 새로 만들기", status_code=409)
        self.assertContains(prompt, "취소", status_code=409)
        self.assertEqual(active_invitations(self.room).count(), 3)
        # Clicking Cancel visits the unchanged invitations page.
        cancel = self.client.get(self.index)
        self.assertNotContains(cancel, "data-invite-replacement")
        self.assertEqual(active_invitations(self.room).count(), 3)
        confirmed = self.client.post(self.issue, self.replace_fields(prompt))
        self.assertRedirects(confirmed, self.index)
        self.assertEqual(active_invitations(self.room).count(), 1)
        for row in (current, old_one, old_two):
            row.refresh_from_db()
            self.assertTrue(row.revoked)
            self.assertFalse(row.issuance_slot)
        self.assertEqual(Membership.objects.values().get(pk=participant.pk), prior_member)
        self.assertEqual(Activity.objects.values().get(pk=activity.pk), prior_activity)
        self.assertEqual(guest.get(reverse("today", args=[self.room.pk])).status_code, 200)
        self.assertEqual(Client().post(reverse("join_preview"), {"token": token_two}).status_code, 410)
        self.assertEqual(guest.post(reverse("join_preview"), {"token": token}).status_code, 410)

    def test_api_confirms_same_scope_and_replayed_post_does_not_create_again(self):
        headers = {"content_type": "application/json"}
        initial = self.client.post(self.api, self.fields(), **headers)
        self.assertEqual(initial.status_code, 201)
        first = Invitation.objects.get(issuance_slot=True)
        pending = self.fields()
        reply = self.client.post(self.api, pending, **headers)
        self.assertEqual(reply.status_code, 409)
        self.assertEqual(reply.json()["error"]["code"], "invitation_replacement_required")
        key = reply.json()["error"]["fields"]["replace_key"]
        done = self.client.post(self.api, {**pending, "replace_key": key}, **headers)
        self.assertEqual(done.status_code, 201)
        replay = self.client.post(self.api, {**pending, "replace_key": key}, **headers)
        self.assertEqual(replay.status_code, 200)
        self.assertTrue(replay.json()["data"]["replayed"])
        self.assertIsNone(replay.json()["data"]["invite_url"])
        self.assertEqual(self.room.invitations.count(), 2)
        self.assertTrue(Invitation.objects.get(pk=first.pk).revoked)
        listing = self.client.get(self.api).json()["data"]["invitations"]
        self.assertEqual([row["id"] for row in listing], [done.json()["data"]["id"]])

    def test_same_snapshot_in_separate_tabs_does_not_revoke_the_new_link(self):
        self.client.post(self.issue, self.fields())
        tab1 = self.client.post(self.issue, self.fields())
        tab2 = self.client.post(self.issue, self.fields())
        first = self.client.post(self.issue, self.replace_fields(tab1))
        self.assertEqual(first.status_code, 302)
        stored = active_invitations(self.room).get()
        second = self.client.post(self.issue, self.replace_fields(tab2))
        self.assertEqual(second.status_code, 409)
        self.assertEqual(active_invitations(self.room).get().pk, stored.pk)
        self.assertNotEqual(second.context["invite_confirmation"]["values"]["replace_key"],
                            tab2.context["invite_confirmation"]["values"]["replace_key"])

    def test_operational_failure_rolls_back_old_link_and_partial_insert(self):
        a, ta = self.historical(issuance_slot=True)
        b, tb = self.historical()
        pending = self.client.post(self.issue, self.fields())
        self.assertEqual(pending.status_code, 409)
        before = list(self.room.invitations.order_by("pk").values())
        with patch("care.services.memberships.bump", side_effect=OperationalError("test rollback")):
            response = self.client.post(self.issue, self.replace_fields(pending))
        self.assertEqual(response.status_code, 503)
        self.assertEqual(list(self.room.invitations.order_by("pk").values()), before)
        self.assertEqual(services.get_invitation(ta).pk, a.pk)
        self.assertEqual(services.get_invitation(tb).pk, b.pk)

    def test_expired_exhausted_revoked_are_hidden_but_preserved(self):
        expired, _ = self.historical(expires_at=timezone.now() - timedelta(seconds=1), issuance_slot=True)
        exhausted, _ = self.historical(uses=3)
        revoked, _ = self.historical(revoked=True)
        self.assertNotContains(self.client.get(self.index), "invitation-list")
        self.assertEqual(self.client.get(self.api).json()["data"]["invitations"], [])
        self.assertEqual(self.client.post(self.issue, self.fields()).status_code, 302)
        self.assertEqual(active_invitations(self.room).count(), 1)
        rows = Invitation.objects.in_bulk((expired.pk, exhausted.pk, revoked.pk))
        self.assertEqual(len(rows), 3)
        self.assertFalse(rows[expired.pk].revoked)
        self.assertFalse(rows[expired.pk].issuance_slot)
        self.assertEqual(rows[exhausted.pk].uses, exhausted.max_uses)
        self.assertTrue(rows[revoked.pk].revoked)
        new = active_invitations(self.room).get()
        stop = reverse("invitation_revoke", args=[self.room.pk, new.pk])
        self.assertEqual(self.client.post(stop).status_code, 302)
        self.assertNotContains(self.client.get(self.index), "invitation-list")
        self.assertTrue(self.room.invitations.filter(pk=new.pk, revoked=True, issuance_slot=False).exists())

    def test_database_rejects_a_second_new_slot_in_the_same_room(self):
        self.historical(issuance_slot=True)
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.historical(issuance_slot=True)
        self.assertEqual(self.room.invitations.filter(issuance_slot=True).count(), 1)
        # Another legacy row can be represented without silently revoking it.
        self.historical()
        self.assertEqual(active_invitations(self.room).count(), 2)

class InvitationConcurrencyTests(TransactionTestCase):
    def setUp(self):
        if connection.vendor == "sqlite" and "mode=memory" in str(connection.settings_dict["NAME"]):
            self.skipTest("This timed writer test needs the isolated file-backed SQLite runner.")
        self.user = get_user_model().objects.create_user(username="parallel_invite_owner")
        form = RoomForm({"name": "초대 동시성 검증 공간", "species": "dog", "timezone": "Asia/Seoul", "use_defaults": "on"})
        self.assertTrue(form.is_valid(), form.errors)
        self.room = services.create_room(self.user, form)
        self.owner = self.room.members.get(role="owner")
        self.web = reverse("invitation_create", args=[self.room.pk])
        self.api = reverse("api_v1:invitations", args=[self.room.pk])

    def race(self, requests):
        browsers = [Client() for _ in requests]
        for browser in browsers:
            browser.force_login(self.user)
        start = Barrier(len(requests))

        def issue(row):
            browser, (api, fields) = row
            close_old_connections()
            try:
                start.wait(10)
                extras = {"content_type": "application/json"} if api else {}
                response = browser.post(self.api if api else self.web, fields, **extras)
                return response.status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=len(browsers)) as group:
            return list(group.map(issue, zip(browsers, requests)))

    def test_web_and_api_simultaneous_first_issue_only_one_active(self):
        similar = {"hours": 24, "max_uses": 3}
        status = self.race([(api, {**similar, "request_token": str(uuid.uuid4())})
                            for api in (False, True, False, True)])
        self.assertEqual(sum(code in (201, 302) for code in status), 1, status)
        self.assertEqual(status.count(409), 3, status)
        self.assertEqual(active_invitations(self.room).count(), 1)
        self.assertEqual(self.room.invitations.count(), 1)

    def test_identical_concurrent_replacement_requests_issue_once(self):
        prior, _ = services.create_invitation(self.owner, 24, 3)
        owner = Client()
        owner.force_login(self.user)
        fields = {"hours": 24, "max_uses": 3, "request_token": str(uuid.uuid4())}
        pending = owner.post(self.api, fields, content_type="application/json")
        self.assertEqual(pending.status_code, 409)
        fields["replace_key"] = pending.json()["error"]["fields"]["replace_key"]
        status = self.race([(api, fields) for api in (True, True, True, True)])
        self.assertEqual(status.count(201), 1, status)
        self.assertEqual(status.count(200), 3, status)
        prior.refresh_from_db()
        self.assertTrue(prior.revoked)
        self.assertEqual(active_invitations(self.room).count(), 1)
        self.assertEqual(self.room.invitations.count(), 2)
