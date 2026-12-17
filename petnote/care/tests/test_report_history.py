"""A bounded report load must equal the same report over complete authorized history."""
from datetime import datetime, time, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.utils import timezone

from care import services
from care.models import Activity, Product
from care.reporting.module_reports import build_report

from .test_functional import CareCase
from care.tests.periods_helpers import RollingPeriods


class ReportHistoryTests(RollingPeriods, CareCase):
    def setUp(self):
        super().setUp()
        self.end = services.local_date(self.room)-timedelta(days=1)

    def record(self, module, days_ago, *, at=None, ended=None, **payload):
        at = at or datetime.combine(self.end-timedelta(days=days_ago), time(12), ZoneInfo(self.room.timezone))
        return Activity.objects.create(room=self.room, author=self.owner, module=module,
                                       occurred_at=at, ended_at=ended, payload=payload, status="done")

    def assert_matches_history(self, *, member=None, days=7, end=None):
        member, end = member or self.owner, end or self.end
        complete = list(Activity.objects.filter(room=self.room).order_by("occurred_at", "created_at", "id"))
        expected = build_report(member, days, end=end, records=complete)
        with patch.object(Activity, "from_db", wraps=Activity.from_db) as loaded:
            actual = build_report(member, days, end=end)
        self.assertEqual(actual, expected)
        self.assertEqual(build_report(member, days, end=end, integrated_only=True)["integrated"],
                         expected["integrated"])
        return actual, loaded.call_count

    def test_integrated_only_omits_distant_stock_but_keeps_visible_window_coverage(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        for offset in range(100, 125):
            self.record("inventory", offset, movement="in", item="historical", quantity="1", unit="piece")
        self.record("inventory", 1, movement="in", item="visible", quantity="2", unit="piece")
        self.record("medication", 1, result="given")
        self.record("walk", 1, minutes="20")
        for member in (self.owner, self.guest):
            with self.subTest(role=member.role):
                full = build_report(member, end=self.end)
                with CaptureQueriesContext(connection) as sql, patch.object(Activity, "from_db", wraps=Activity.from_db) as loaded:
                    compact = build_report(member, end=self.end, integrated_only=True)
                self.assertEqual(compact["integrated"], full["integrated"])
                self.assertLessEqual(loaded.call_count, 3)
                self.assertFalse(any('"care_routine"' in item["sql"] for item in sql.captured_queries))

    def test_old_unlinked_daily_records_do_not_grow_materialization(self):
        at = datetime.combine(self.end-timedelta(days=200), time(12), ZoneInfo(self.room.timezone))
        Activity.objects.bulk_create([
            Activity(room=self.room, author=self.owner, module="meal",
                     occurred_at=at+timedelta(minutes=i), payload={"quantity": "20", "unit": "g"})
            for i in range(600)
        ])
        for offset in range(14):
            self.record("meal", offset, quantity="20", consumed="15", unit="g")
        result, loaded = self.assert_matches_history()
        self.assertEqual(result["record_count"], 7)
        self.assertLessEqual(loaded, 16)

    def test_old_short_intervals_and_superseded_weights_leave_the_same_report(self):
        from django.template.loader import render_to_string
        for offset in (2, 5, 9, 160):
            self.record("weight", offset, weight=str(8 + offset), unit="kg", bcs="4", bcs_by="vet")
        for offset in range(50, 90):
            self.record("sleep", offset, kind="rest", minutes="30.5")
        self.record("sleep", 120, kind="rest", minutes=None)
        self.record("sleep", 130, kind="rest", minutes=str(125 * 24 * 60))
        self.record("walk", 3, minutes="20")
        self.record("meal", 4, quantity="25", unit="g")
        for member in (self.owner, self.guest):
            with self.subTest(role=member.role):
                full, loaded = self.assert_matches_history(member=member)
                self.assertLess(loaded, 15)
                compact = build_report(member, end=self.end, module="weight", card_only=True)
                def weight_fragment(report):
                    card = next(card for card in report["module_cards"] if card["key"] == "weight")
                    return render_to_string("care/statistics/_module_comparison.html", {
                        "member": member, "room": self.room, "report": report, "comparison": card,
                    })
                self.assertEqual(weight_fragment(compact), weight_fragment(full))

    def test_old_weights_bcs_measurement_interval_and_legacy_overlap_are_preserved(self):
        self.record("weight", 150, weight="invalid", unit="kg", bcs="4", bcs_by="vet")
        self.record("weight", 90, weight="8", unit="kg")
        self.record("weight", 60, weight="8.2", unit="kg")
        self.record("meal", 80, quantity="30", consumed="25", unit="g")
        self.record("observation", 80, category="food_change", detail="먹이 종류 변경")
        self.record("reproduction", 70, kind="growth", detail="이전 생활 기록")
        # Existing records can precede today's duration validation rules.
        self.record("walk", 100, minutes=str(20*24*60))
        self.record("walk", 95, minutes="10",
                    ended=datetime.combine(self.end-timedelta(days=85), time(12), ZoneInfo(self.room.timezone)))
        self.record("walk", 120, minutes="10",
                    ended=datetime.combine(self.end-timedelta(days=120), time(12, 10), ZoneInfo(self.room.timezone)))
        result, _ = self.assert_matches_history()
        self.assertEqual(result["latest_weight"]["text"], "8.2")
        self.assertEqual(result["bcs_card"]["score"], 4)
        self.assertEqual(len(result["weight_interval"]["notes"]), 2)
        card = result["integrated"]["cards"][0]
        self.assertTrue(any(part["label"] == "지난 측정 이후 총 활동 시간" for part in card["breakdown"]))

    def test_recent_measurements_with_no_scores_skip_older_unscored_weights(self):
        for offset in range(40, 80):
            self.record("weight", offset, weight="8", unit="kg")
        for offset in (2, 4, 6):
            self.record("weight", offset, weight="8.1", unit="kg")
        self.record("weight", 150, weight="8", unit="kg", bcs=5, bcs_by="guardian")
        self.record("weight", 100, weight="invalid", unit="kg", bcs="4")
        for score in (None, False, "", 0):
            self.record("weight", 90, weight="8", unit="kg", bcs=score)
        report, loaded = self.assert_matches_history()
        self.assertLessEqual(loaded, 5)
        self.assertEqual(report["bcs_card"]["score"], 4)
        integrated_weight = report["integrated"]["cards"][0]
        score = next(row for row in integrated_weight["breakdown"] if row["label"] == "체형 점수(BCS)")
        self.assertEqual(score["value"], "4")
        self.assertIn("평가자 없음", score["change"])

    def test_legacy_incomplete_weight_keeps_real_measurement_and_separate_bcs(self):
        from django.core.management import call_command
        from care.reporting.stats import get_statistics
        from care.presentation.dashboard import board_records

        call_command("seed_references", verbosity=0)
        real = self.record("weight", 150, weight="8000", unit="g", bcs="5")
        for offset in range(10, 20):
            self.record("weight", offset, weight="unmeasured", unit="kg", bcs="unknown")
        self.record("weight", 0, unit="kg")
        self.record("weight", 1, weight="500", unit="unknown")
        self.record("weight", 2, weight="0", unit="kg")
        self.record("weight", -1, weight="99", unit="kg")
        start, end = self.end-timedelta(days=6), self.end
        for member in (self.owner, self.guest):
            with self.subTest(role=member.role):
                full = list(Activity.objects.filter(room=self.room))
                bounded = board_records(member, end, module="weight")
                expected = get_statistics(self.room, "weight", start, end, all_records=full, member=member)
                self.assertEqual(expected["primary"], "8")
                self.assertEqual(expected["measurement_date"], real.occurred_at.date())
                self.assertEqual(expected["reference"]["value"], "5")
                self.assertEqual(get_statistics(self.room, "weight", start, end, member=member), expected)
                self.assertEqual(get_statistics(self.room, "weight", start, end, all_records=bounded, member=member), expected)
                self.assertIsNone(get_statistics(self.room, "weight", start, end, all_records=[], member=member).get("measurement_date"))

    def test_opening_stocktakes_unknown_links_and_unlinked_food_keep_the_same_ledger(self):
        self.record("inventory", 300, item="사료", movement="in", quantity="1000", unit="g")
        self.record("meal", 200, quantity="20", unit="g",
                    _stock={"item": "사료", "unit": "g", "quantity": "20"})
        self.record("meal", 100, quantity=None, unit="g",
                    _stock={"item": "사료", "unit": "g", "quantity": None})
        self.record("inventory", 80, item="사료", movement="set", quantity="500", unit="g")
        self.record("treat", 1, quantity="10", unit="g",
                    _stock={"item": "사료", "unit": "g", "quantity": "10"})
        self.record("meal", 50, quantity="900", unit="g", product_id=str(self.product.pk))
        self.record("hygiene", 120, task="teeth", _stock="legacy invalid link")
        for stock in (None, False, {}):
            self.record("meal", 30, quantity="100", unit="g", _stock=stock)
        result, _ = self.assert_matches_history()
        self.assertEqual(result["inventory"]["items"][0]["balance"], 490)
        self.assertEqual(len(result["inventory"]["issues"]), 1)

    def test_sensitive_stock_and_disabled_module_subsets_keep_live_visibility(self):
        Product.objects.create(room=self.room, name="기록용 물품", category="medicine",
                               stock_item="처방 물품", stock_unit="piece")
        self.record("inventory", 100, item="처방 물품", movement="in", quantity="30", unit="piece")
        self.record("medication", 80, result="given",
                    _stock={"item": "처방 물품", "unit": "piece", "quantity": "1"})
        self.record("walk", 8, minutes="30")
        self.record("walk", 1, minutes="20")
        self.record("grooming", 1, task="brush")
        self.record("reproduction", 1, kind="care_change", detail="관리 방식 변경")
        for keys in (("walk",), ("walk", "inventory"), ("hygiene", "observation")):
            self.room.module_settings.update(enabled=False)
            self.room.module_settings.filter(key__in=keys).update(enabled=True)
            for member in (self.owner, self.guest):
                with self.subTest(modules=keys, role=member.role):
                    self.assert_matches_history(member=member)

    def test_sleep_legacy_history_and_midnight_observations_keep_periods(self):
        self.room.timezone = "America/Los_Angeles"
        self.room.save(update_fields=["timezone"])
        midnight = datetime.combine(self.end-timedelta(days=13), time.min, ZoneInfo(self.room.timezone))
        self.record("walk", 0, at=midnight-timedelta(minutes=10), minutes="30")
        self.record("sleep", 60, minutes=str(61*24*60), kind="sleep")
        self.record("sleep", 300, minutes=None, kind="rest")
        for days in (7, 30, 90):
            with self.subTest(days=days):
                self.assert_matches_history(days=days)

    def test_historical_report_keeps_today_observation_but_not_future_weight_or_stock(self):
        self.record("weight", 10, weight="8", unit="kg")
        self.record("weight", -1, weight="9", unit="kg")
        today = self.record("observation", -1, category="energy", condition="different", detail="오늘 관찰")
        self.record("inventory", -1, item="사료", movement="in", quantity="500", unit="g")
        self.record("sleep", -1, minutes=None, kind="rest")
        for kwargs in ({"status": "active"}, {"voided": True}, {"status": "planned"}):
            row = self.record("weight", 1, weight="99", unit="kg")
            Activity.objects.filter(pk=row.pk).update(**kwargs)
        self.record("weight", -3, weight="99", unit="kg")
        result, _ = self.assert_matches_history(end=self.end-timedelta(days=5))
        self.assertEqual(result["latest_weight"]["text"], "8")
        self.assertEqual(result["today_observations"][0]["date"], today.occurred_at)
        self.assertEqual(result["inventory"]["items"], [])

    def test_malformed_old_private_link_does_not_crash_or_reveal_guest_inventory(self):
        self.record("inventory", 100, item="과거 비공개 물품", movement="in", quantity="30", unit="piece")
        self.record("medication", 80, result="given",
                    _stock={"item": "과거 비공개 물품", "unit": "piece", "quantity": "1"})
        self.record("medication", 70, result="given", _stock="확인할 이전 연결")
        self.record("inventory", 50, item="공개 물품", movement="in", quantity="2", unit="piece", _supply="이전 형식")
        result, _ = self.assert_matches_history(member=self.guest)
        self.assertEqual([item["name"] for item in result["inventory"]["items"]], ["공개 물품"])
        self.assertNotIn("과거 비공개 물품", str(result))
        self.assertNotIn("확인할 이전 연결", str(result))
