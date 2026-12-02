"""Exercise overlapping signed-in page loads on a loopback Django test server."""
import json
import math
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from http.client import HTTPConnection
from threading import Barrier
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client, LiveServerTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from care.models import Activity, Membership, ModuleSetting, Room


@override_settings(SECURE_SSL_REDIRECT=False)
class ConcurrentPageTests(LiveServerTestCase):
    host = "127.0.0.1"

    @classmethod
    def _make_connections_override(cls):
        # Django's in-memory test database is a shared-cache URI. Concurrent
        # HTTP handlers each need their own connection and cursor.
        return {}

    def make_room(self, label):
        user = get_user_model().objects.create_user("benchmark-owner-" + label)
        room = Room.objects.create(owner=user, name="shared-space-" + label, species="dog")
        owner = Membership.objects.create(room=room, user=user, display_name="Owner", role="owner")
        ModuleSetting.objects.bulk_create([
            ModuleSetting(room=room, key=module, enabled=True, pinned=True, position=index)
            for index, module in enumerate(("walk", "weight", "medication"))
        ])
        now = timezone.now()
        history = [
            Activity(room=room, author=owner, performer=owner, module="walk", status="done",
                     occurred_at=now - timedelta(hours=index + 1), payload={"minutes": "15"})
            for index in range(512)
        ]
        Activity.objects.bulk_create(history)
        marker = "private-measurement-" + label
        private = Activity.objects.create(room=room, author=owner, performer=owner, module="medication",
            status="done", occurred_at=now, note=marker, payload={"medicine": marker, "result": "given"})
        return room, user, private

    def test_sessions_remain_isolated_under_concurrent_load(self):
        rooms = [self.make_room(label) for label in ("alpha", "beta")]
        sessions = []
        for index in range(8):
            room_index = index % len(rooms)
            room, owner, private = rooms[room_index]
            other = rooms[1 - room_index][0]
            manager = index < 2
            user = owner
            if not manager:
                user = get_user_model().objects.create_user(f"benchmark-carer-{index}")
                Membership.objects.create(room=room, user=user, display_name=f"Carer {index}", role="guest")
            client = Client()
            client.force_login(user)
            cookie = client.cookies[settings.SESSION_COOKIE_NAME].OutputString(attrs=[])
            sessions.append((cookie, room, private, other, manager))

        endpoint = urlsplit(self.live_server_url)
        record_count = Activity.objects.count()

        def visit(session, gate):
            cookie, room, private, other, manager = session
            timings = []
            routes = [
                ("today", reverse("today", args=[room.pk]), 200),
                ("records", reverse("records", args=[room.pk]), 200),
                ("overview", reverse("overview", args=[room.pk]), 200),
                ("detail", reverse("record_detail", args=[room.pk, private.pk]), 200 if manager else 403),
            ]
            gate.wait(timeout=30)
            for _ in range(3):
                for name, path, status in routes:
                    http = HTTPConnection(endpoint.hostname, endpoint.port, timeout=45)
                    try:
                        start = time.perf_counter()
                        http.request("GET", path, headers={"Cookie": cookie})
                        response = http.getresponse()
                        body = response.read().decode("utf-8")
                        timings.append((name, (time.perf_counter() - start) * 1000))
                        self.assertEqual(response.status, status, name)
                        self.assertNotIn(other.name, body)
                        if status == 200:
                            self.assertIn(room.name, body)
                        if name == "detail" and manager:
                            self.assertIn(private.note, body)
                        if not manager:
                            self.assertNotIn(private.note, body)
                    finally:
                        http.close()
            return timings

        summary = []
        with self.assertLogs("django.request", level="WARNING") as reported:
            for clients in (1, 4, 8):
                gate = Barrier(clients)
                with ThreadPoolExecutor(max_workers=clients) as pool:
                    start = time.perf_counter()
                    futures = [pool.submit(visit, session, gate) for session in sessions[:clients]]
                    observations = [item for future in futures for item in future.result()]
                    seconds = time.perf_counter() - start
                # Permission responses are verified, but only successful, same-mix
                # page renders contribute to the comparable latency distribution.
                ok = sorted(ms for name, ms in observations if name != "detail")
                summary.append({"clients": clients, "requests": len(observations), "page_samples": len(ok),
                    "p50_ms": round(statistics.median(ok), 1), "p95_ms": round(ok[math.ceil(.95 * len(ok)) - 1], 1),
                    "requests_per_second": round(len(observations) / seconds, 1)})
        self.assertTrue(all(getattr(entry, "status_code", 0) == 403 for entry in reported.records))
        self.assertEqual(Activity.objects.count(), record_count)
        print("Concurrent loopback HTTP " + json.dumps({"database": connection.vendor, "levels": summary}))
