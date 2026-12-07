from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import connection, connections
from django.test import TransactionTestCase

from care import services
from care.models import AuditEvent, Membership, Room
from care.services.notice_preferences import preference_state, save_notice_choices


class NoticePreferenceRaces(TransactionTestCase):
    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("Independent PostgreSQL transactions are required.")
        users = get_user_model().objects
        a = users.create_user(username="synthetic_notice_owner")
        b = users.create_user(username="synthetic_notice_member")
        self.room = Room.objects.create(owner=a, name="돌봄 공간", species="dog")
        self.owner = Membership.objects.create(room=self.room, role="owner", user=a, display_name="방장")
        self.reader = Membership.objects.create(room=self.room, role="guest", user=b, display_name="참여자")

    def parallel(self, first, second):
        ready = Barrier(2)

        def run(action):
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout = '7s'")
                    cursor.execute("SELECT pg_backend_pid()")
                    pid = cursor.fetchone()[0]
                ready.wait(timeout=8)
                try:
                    action()
                    return pid, "saved"
                except services.Conflict:
                    return pid, "conflict"
                except PermissionDenied:
                    return pid, "denied"
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = [pool.submit(run, fn) for fn in (first, second)]
            results = [call.result(timeout=10) for call in calls]
        self.assertNotEqual(results[0][0], results[1][0])
        return [value for _, value in results]

    def test_different_choices_from_same_snapshot_do_not_overwrite_winner(self):
        outcomes = self.parallel(lambda: save_notice_choices(self.reader, True, ["stock"], "11111"),
                                 lambda: save_notice_choices(self.reader, True, ["record"], "11111"))
        self.assertCountEqual(outcomes, ["saved", "conflict"])
        self.reader.refresh_from_db()
        self.assertIn(preference_state(self.reader), ["10001", "10010"])
        self.assertEqual(AuditEvent.objects.filter(action="member.preferences.updated").count(), 1)

    def test_removal_and_preferences_leave_access_revoked(self):
        outcomes = self.parallel(lambda: save_notice_choices(self.reader, False, ["stock"], "11111"),
                                 lambda: services.change_member(self.owner, self.reader.pk, "remove"))
        self.assertEqual(outcomes[1], "saved")
        self.assertIn(outcomes[0], ["saved", "denied"])
        self.reader.refresh_from_db()
        self.assertFalse(self.reader.active)
        with self.assertRaises(PermissionDenied):
            save_notice_choices(self.reader, True, ["stock"], preference_state(self.reader))
