"""Query-count regressions for the record list and its three-row previews."""
from datetime import timedelta

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from care import services
from care.models import Activity
from care.services.record_browsing import category_counts, category_previews
from care.services.record_visibility import SHARED_TITLE

from .test_functional import CareCase


class BrowseBatchCostTests(CareCase):
    def row(self, module, at, **extra):
        return Activity.objects.create(
            room=self.room, author=self.owner, performer=self.owner,
            module=module, occurred_at=at, **extra,
        )

    def test_complete_sparse_preview_does_not_rank_the_full_history(self):
        now = timezone.now()
        for n in range(16):
            self.row("meal", now - timedelta(days=10+n))
        meals = [self.row("meal", now - timedelta(minutes=n)) for n in range(3)]
        only_walk = self.row("walk", now)
        query = Activity.objects.filter(room=self.room, voided=False)
        counts = category_counts(query, {"meal", "walk"})

        with self.assertNumQueries(1):
            previews = category_previews(query, counts)
        self.assertEqual([row.pk for row in previews["nutrition"]], [row.pk for row in meals])
        self.assertEqual([row.pk for row in previews["activity"]], [only_walk.pk])

    def test_visible_sleep_cards_fetch_historical_routines_in_one_batch(self):
        day = services.local_date(self.room).isoformat()
        for n in range(6):
            routine = self.routine(("sleep", "medication"))
            version = routine.versions.get()
            version.snapshot.update(name=f"private mixed {n}", note=f"private note {n}")
            version.save(update_fields=["snapshot"])
            item = routine.items.get(module="sleep")
            self.row("sleep", timezone.now(), note=version.snapshot["note"], payload={
                "_entry_kind": "routine", "routine_title": version.snapshot["name"],
                "_schedule": {"item_id": str(item.pk), "date": day},
            })

        client = self.client_for(self.guest)
        url = reverse("records", args=[self.room.pk])
        for options, expected_count in (({"category": "activity"}, 6), ({}, 3)):
            with self.subTest(options=options):
                with CaptureQueriesContext(connection) as queries:
                    response = client.get(url, {"layout": "desktop", **options})
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, "private mixed")
                self.assertNotContains(response, "private note")
                if options:
                    rows = response.context["page_obj"].object_list
                else:
                    rows = next(s["recent"] for s in response.context["record_sections"]
                                if s["key"] == "activity")
                self.assertEqual(len(rows), expected_count)
                for row in rows:
                    self.assertEqual((row.shared_payload["routine_title"], row.shared_note),
                                     (SHARED_TITLE, ""))
                version_reads = [q for q in queries if 'FROM "care_routineversion"' in q["sql"]
                                 and 'JOIN "care_routineitem"' in q["sql"]]
                self.assertEqual(len(version_reads), 1)
