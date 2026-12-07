"""Room ownership, account erasure and archived access under current permissions."""

import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import OperationalError, connection, connections
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from care import services
from care.forms import RoomForm
from care.models import (
    ActionReceipt,
    Activity,
    AuditEvent,
    AutomaticRecordRule,
    AutomaticRuleVersion,
    GoogleAccount,
    Membership,
    NoticeDismissal,
    Room,
    Routine,
    RoutineItem,
)
from care.services import accounts, automation
from care.tests.test_functional import CareCase


class AccountLifecycleTests(CareCase):
    def recently_signed_in(self, client):
        session = client.session
        session["account_verified_at"] = time.time()
        session.save()

    def test_transfer_confirms_version_role_invites_and_revokes_old_owner_operations(self):
        _, token = services.create_invitation(self.owner, 1, 2)
        url = reverse("account_transfer", args=[self.room.pk, self.member.pk])
        response = self.client.get(url)
        self.assertContains(response, "관리자로 남아요")
        data = {"revision": str(response.context["room"].revision), "confirmation": self.room.name + " 이전"}
        self.assertEqual(self.client.post(url, {**data, "confirmation": "틀린 문구"}).status_code, 422)
        self.assertEqual(self.client.post(url, {**data, "revision": "0"}).status_code, 409)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(self.client.post(url, data).status_code, 403)
        self.room.refresh_from_db()
        self.assertEqual(self.room.owner_id, self.member_user.pk)
        self.assertEqual(self.room.members.get(role="owner").pk, self.member.pk)
        self.assertEqual(self.room.members.get(pk=self.owner.pk).role, "admin")
        self.assertEqual(self.room.audit.filter(action="room.owner.transferred").count(), 1)
        with self.assertRaises(ValidationError):
            services.get_invitation(token)
        with self.assertRaises(PermissionDenied):
            services.delete_room(self.owner, self.room.name + " 삭제")

    def test_transfer_rechecks_target_eligibility_and_csrf(self):
        def url(person):
            return reverse("account_transfer", args=[self.room.pk, person.pk])
        self.assertEqual(self.client.get(url(self.other_room.members.get(role="owner"))).status_code, 404)
        self.assertEqual(self.client.get(url(self.guest)).status_code, 404)
        self.assertEqual(self.client_for(self.admin).get(url(self.member)).status_code, 403)
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner_user)
        self.assertEqual(client.post(url(self.member), {}).status_code, 403)
        services.change_member(self.owner, self.member.pk, "remove")
        self.assertEqual(self.client.post(url(self.member), {}).status_code, 404)
        with self.assertRaises(ValidationError):
            services.leave_room(self.owner)

    def test_owned_spaces_must_be_resolved_even_when_archived_or_solo(self):
        for person, room in ((self.owner, self.room), (self.other_room.members.get(role="owner"), self.other_room)):
            client = self.client_for(person)
            self.recently_signed_in(client)
            services.archive_room(person, room.name)
            response = client.get(reverse("account_manage"))
            self.assertContains(response, "보관한 공간 1개")
            closed = client.post(reverse("account_close"), {
                "confirmation": "계정 탈퇴", "impact": response.context["impact"]})
            self.assertEqual(closed.status_code, 409)
            room.refresh_from_db()
            self.assertTrue(room.archived_at)
            url = reverse("account_restore", args=[room.pk])
            payload = {"revision": str(room.revision), "confirmation": room.name + " 복구"}
            self.assertEqual(self.client_for(self.admin).post(url, payload).status_code, 403)
            self.assertEqual(client.post(url, {**payload, "confirmation": ""}).status_code, 422)
            self.assertEqual(client.post(url, payload).status_code, 302)
            self.assertEqual(client.post(url, payload).status_code, 409)
            self.assertIsNone(Room.objects.get(pk=room.pk).archived_at)

    def test_close_preserves_shared_care_but_erases_account_identity_sessions_and_preferences(self):
        user = self.admin_user
        user_pk = user.pk
        GoogleAccount.objects.create(user=user, subject="synthetic-account-case")
        record = self.make("meal", member=self.admin)
        routine = Routine.objects.create(room=self.room, name="합성 일정", at="09:00",
            start_date=services.local_date(self.room), assignee=self.admin)
        receipt = ActionReceipt.objects.create(actor=self.admin, room=self.room, operation="record",
            request_hash="synthetic", token=uuid.uuid4())
        NoticeDismissal.objects.create(member=self.admin, notice_key="synthetic", stage="due")
        another = self.client_for(self.admin)
        client = self.client_for(self.admin)
        self.recently_signed_in(client)
        before = client.get(reverse("account_manage"))
        data = {"impact": before.context["impact"], "confirmation": "계정 탈퇴"}
        self.assertEqual(client.post(reverse("account_close"), {**data, "impact": "invalid"}).status_code, 409)
        self.assertEqual(client.post(reverse("account_close"), {**data, "confirmation": ""}).status_code, 422)
        self.assertEqual(client.post(reverse("account_close"), data).status_code, 302)
        self.assertFalse(get_user_model().objects.filter(pk=user_pk).exists())
        self.assertFalse(GoogleAccount.objects.filter(subject="synthetic-account-case").exists())
        self.admin.refresh_from_db()
        self.assertIsNone(self.admin.user_id)
        self.assertFalse(self.admin.active)
        self.assertFalse(self.admin.notices_enabled)
        self.assertEqual(self.admin.display_name, "탈퇴한 구성원")
        self.assertEqual(self.admin.muted_notice_types, [])
        self.assertTrue(self.admin.guest_key)
        self.assertFalse(ActionReceipt.objects.filter(pk=receipt.pk).exists())
        self.assertFalse(NoticeDismissal.objects.filter(member=self.admin).exists())
        self.assertTrue(Activity.objects.filter(pk=record.pk, author=self.admin).exists())
        self.assertTrue(record.revisions.filter(actor=self.admin).exists())
        self.assertTrue(AuditEvent.objects.filter(room=self.room, actor=self.admin, action="member.account.closed").exists())
        routine.refresh_from_db()
        self.assertIsNone(routine.assignee_id)
        self.assertIsNone(routine.versions.first().snapshot["assignee_id"])
        self.assertEqual(another.get(reverse("today", args=[self.room.pk])).status_code, 404)
        self.assertEqual(client.post(reverse("account_close"), data).status_code, 403)
        self.assertFalse(any(row.get_decoded().get("_auth_user_id") == str(user_pk) for row in Session.objects.all()))
        self.assertEqual(self.client.get(reverse("today", args=[self.room.pk])).status_code, 200)

    def test_rollback_old_preview_recent_login_and_public_demo(self):
        client = self.client_for(self.admin)
        page = client.get(reverse("account_manage"))
        data = {"impact": page.context["impact"], "confirmation": "계정 탈퇴"}
        self.assertEqual(client.post(reverse("account_close"), data).status_code, 403)
        self.recently_signed_in(client)
        services.change_member(self.owner, self.admin.pk, "demote")
        self.assertEqual(client.post(reverse("account_close"), data).status_code, 409)
        data["impact"] = client.get(reverse("account_manage")).context["impact"]
        with patch("care.services.accounts.bump", side_effect=OperationalError("synthetic failure")):
            self.assertEqual(client.post(reverse("account_close"), data).status_code, 503)
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.active)
        self.assertEqual(self.admin.user_id, self.admin_user.pk)
        with override_settings(PUBLIC_DEMO=True):
            self.assertEqual(client.post(reverse("account_close"), data).status_code, 403)
        self.assertEqual(client.post(reverse("account_close"), data).status_code, 302)

    def test_inactive_owner_from_an_older_request_cannot_transfer_or_restore(self):
        owner_user = self.owner.user
        get_user_model().objects.filter(pk=owner_user.pk).update(is_active=False)
        with self.assertRaises(PermissionDenied):
            accounts.transfer_owner(self.owner, self.member.pk, str(self.room.revision), self.room.name + " 이전")
        archived = timezone.now()
        Room.objects.filter(pk=self.room.pk).update(archived_at=archived)
        with self.assertRaises(PermissionDenied):
            accounts.restore_room(owner_user, self.room.pk, str(self.room.revision), self.room.name + " 복구")
        self.room.refresh_from_db()
        self.assertEqual(self.room.archived_at, archived)
        self.assertEqual(self.room.owner_id, owner_user.pk)

    def test_archive_interval_and_revoked_invitations_remain_closed_after_restore(self):
        _, token = services.create_invitation(self.owner, 168, 2)
        now = timezone.now()
        routine = Routine.objects.create(room=self.room, name="합성 급수", at="09:00", start_date=now.date())
        item = RoutineItem.objects.create(routine=routine, module="water")
        rule = AutomaticRecordRule.objects.create(room=self.room, item=item, configured_by=self.owner, enabled=True)
        snapshot = {"enabled": True, "schedule": {"active": True, "start_date": "2000-01-01",
            "weekdays": list(range(7)), "timezone": "UTC", "at": "09:00"}}
        AutomaticRuleVersion.objects.create(rule=rule, number=1, effective_at=now - timedelta(days=7), snapshot=snapshot)
        services.archive_room(self.owner, self.room.name)
        Room.objects.filter(pk=self.room.pk).update(archived_at=now - timedelta(days=3))
        self.room.refresh_from_db()
        accounts.restore_room(self.owner_user, self.room.pk, str(self.room.revision), self.room.name + " 복구")
        versions = list(rule.versions.all())
        self.assertEqual([v.snapshot["enabled"] for v in versions], [True, False, True])
        self.assertIsNone(automation._candidate(versions, (now-timedelta(days=2)).date(), now))
        with self.assertRaises(ValidationError):
            services.get_invitation(token)


class AccountRaceTests(TransactionTestCase):
    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("Requires independent PostgreSQL row locks.")
        users = [get_user_model().objects.create_user(username=f"synthetic_account_{n}") for n in range(3)]
        self.room = services.create_room(users[0], RoomForm({"name": "동시성", "species": "dog", "timezone": "UTC"}))
        self.owner = self.room.members.get(role="owner")
        self.targets = [Membership.objects.create(room=self.room, user=u, role="guest", display_name="참여자")
                        for u in users[1:]]
        self.room.refresh_from_db()

    def race(self, operations):
        barrier = Barrier(2)
        def invoke(operation):
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout = '6s'")
                barrier.wait(timeout=8)
                try:
                    operation()
                except (ValidationError, PermissionDenied):
                    return False
                return True
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(invoke, operations))

    def transfer(self, target):
        accounts.transfer_owner(self.owner, target.pk, str(self.room.revision), self.room.name + " 이전")

    def assert_owner_consistent(self):
        self.room.refresh_from_db()
        self.assertEqual(self.room.members.get(role="owner", active=True).user_id, self.room.owner_id)

    def test_two_transfers_only_one_wins(self):
        self.assertEqual(sum(self.race([lambda: self.transfer(self.targets[0]),
            lambda: self.transfer(self.targets[1])])), 1)
        self.assert_owner_consistent()

    def test_target_close_or_transfer_never_leaves_orphan(self):
        target = self.targets[0]
        user = target.user
        signature = accounts.impact_signature(accounts.memberships_for(user))
        self.assertEqual(sum(self.race([lambda: self.transfer(target),
            lambda: accounts.close_account(user, signature, "계정 탈퇴")])), 1)
        self.assert_owner_consistent()

    def test_transfer_against_removal(self):
        target = self.targets[0]
        self.assertEqual(sum(self.race([lambda: self.transfer(target),
            lambda: services.change_member(self.owner, target.pk, "remove")])), 1)
        self.assert_owner_consistent()
