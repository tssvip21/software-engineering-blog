"""Bound read work while preserving evidence, stock history and access filters."""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from care import services
from care.inventory import ledger, supplies
from care.models import Activity
from care.reporting.integrated import Context, quantitative_facts
from care.services.organization import CATEGORIES
from care.views.browsing import category_previews
from care.tests.test_functional import CareCase


class ReadCostContracts(CareCase):
    def row(self, module, days=1, **payload):
        return Activity.objects.create(
            room=self.room, author=self.owner, performer=self.owner,
            module=module, occurred_at=timezone.now()-timedelta(days=days),
            payload=payload,
        )

    def test_food_aggregation_is_linear_and_keeps_partially_observed_days(self):
        now = timezone.now()
        end = services.local_date(self.room)-timedelta(days=1)
        rows = []
        for offset in (1, 2, 3, 8, 9, 10):
            for index in range(40):
                rows.append(Activity(
                    room=self.room, author=self.owner, module="meal",
                    occurred_at=now-timedelta(days=offset),
                    payload={"quantity": "20", "consumed": "15", "unit": "g"},
                ))
        rows[0].payload["consumed"] = None
        ctx = Context(self.owner, {"start": end-timedelta(days=6), "end": end,
                                  "days": 7, "enabled": {"meal"}}, rows, now)
        original = Activity.__eq__
        comparisons = 0

        def compare(left, right):
            nonlocal comparisons
            comparisons += 1
            return original(left, right)

        with patch.object(Activity, "__eq__", compare):
            quantitative_facts(ctx)
        facts = {fact["key"]: fact for fact in ctx.facts}
        offered = facts["meal_provided_g_observed"]
        consumed = facts["meal_consumed_g_observed"]
        self.assertEqual(offered["before"]["value"], Decimal(800))
        self.assertEqual(offered["recent"]["value"], Decimal(800))
        self.assertEqual(consumed["before"]["value"], Decimal(600))
        self.assertEqual(consumed["recent"]["value"], Decimal(600))
        self.assertEqual(consumed["recent"]["days"], 2)
        self.assertEqual(consumed["missing"], 1)
        self.assertFalse(consumed["sufficient"])
        self.assertLessEqual(comparisons, len(rows)*8)

    def test_stock_read_excludes_unlinked_rows_but_keeps_legacy_evidence(self):
        self.row("inventory", 400, item="Food", movement="in", quantity="1000", unit="g")
        self.row("meal", 200, _stock={"item": "Food", "unit": "g", "quantity": None})
        self.row("inventory", 30, item="Food", movement="set", quantity="50", unit="g")
        recent = self.row("meal", _stock={"item": "Food", "unit": "g", "quantity": "10"})
        invalid = self.row("hygiene", 100, _stock="Legacy invalid binding")
        for binding in (None, False, {}):
            self.row("meal", 20, _stock=binding)
        unrelated = [self.row("meal", 3, quantity="100", unit="g") for _ in range(40)]
        other = self.row("meal", _stock={"item": "Food", "unit": "g", "quantity": "10"})
        Activity.objects.filter(pk=other.pk).update(room=self.other_room)
        future = self.row("inventory", -1, item="Food", movement="in", quantity="500", unit="g")
        expected = ledger.ledger(Activity.objects.filter(
            room=self.room, status="done", voided=False, occurred_at__lte=timezone.now()))
        loaded = list(ledger.records_for(self.room))
        result = ledger.ledger(loaded)
        self.assertEqual(result, expected)
        self.assertEqual(result["items"][0]["balance"], Decimal(40))
        self.assertEqual(result["items"][0]["unknown_ids"], [])
        self.assertEqual([issue["id"] for issue in result["issues"]], [str(invalid.pk)])
        self.assertIn(str(recent.pk), [event["id"] for event in result["events"]])
        self.assertEqual(len(loaded), 8)
        self.assertFalse({row.pk for row in unrelated+[other, future]} & {row.pk for row in loaded})

    def test_stock_links_only_render_the_eight_recent_events(self):
        self.row("inventory", 40, item="Food", movement="in", quantity="1000", unit="g")
        meals = [self.row("meal", 20-index, _stock={"item": "Food", "unit": "g", "quantity": "10"})
                 for index in range(20)]
        with patch("care.inventory.supplies.reverse", wraps=reverse) as routes:
            result = supplies.stock_view(self.owner)
        item = result["items"][0]
        self.assertEqual(item["balance"], Decimal(800))
        self.assertEqual(len(item["events"]), 21)
        self.assertEqual([event["id"] for event in item["recent_events"]],
                         [str(row.pk) for row in reversed(meals[-8:])])
        detail_calls = [call for call in routes.call_args_list if call.args[0] == "record_detail"]
        self.assertEqual(len(detail_calls), 8)

    def test_category_previews_keep_filters_tie_order_and_eager_authors(self):
        now = timezone.now()-timedelta(days=1)
        for module in ("meal", "walk", "toilet", "hygiene"):
            rows = [self.row(module, label="Selected" if index % 2 else "Other") for index in range(10)]
            Activity.objects.filter(pk__in=[row.pk for row in rows]).update(occurred_at=now, created_at=now)
        self.row("medication", label="Selected")
        cancelled = self.row("walk", label="Selected")
        Activity.objects.filter(pk=cancelled.pk).update(voided=True)
        foreign = self.row("walk", label="Selected")
        Activity.objects.filter(pk=foreign.pk).update(room=self.other_room)
        query = supplies.visible_records(self.guest, Activity.objects.all()).filter(
            voided=False, payload__label="Selected").select_related("author", "performer")
        expected_rows = list(query.order_by("-occurred_at", "-created_at", "-id"))
        categories = [{"key": key, "count": sum(row.module in modules for row in expected_rows),
                       "modules": [{"key": module} for module in modules]}
                      for key, (_, modules) in CATEGORIES.items()]
        with CaptureQueriesContext(connection) as captured:
            result = category_previews(query, categories)
        self.assertEqual(len(captured), 1)
        for key, (_, modules) in CATEGORIES.items():
            wanted = [row.pk for row in expected_rows if row.module in modules][:3]
            self.assertEqual([row.pk for row in result.get(key, [])], wanted)
        with self.assertNumQueries(0):
            self.assertTrue(all(row.author.display_name for rows in result.values() for row in rows))
            self.assertTrue(all(row.performer.display_name for rows in result.values() for row in rows))
        self.assertNotIn(cancelled.pk, {row.pk for rows in result.values() for row in rows})
        self.assertNotIn(foreign.pk, {row.pk for rows in result.values() for row in rows})
