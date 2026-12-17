"""Independent arithmetic checked through record forms, reports and chart payloads."""
import json
import re
from datetime import date, datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.urls import reverse
from django.utils import timezone

from care import services
from care.demo_fixtures import record_data
from care.forms import RoomForm
from care.models import Activity

from .test_functional import CareCase
from care.tests.periods_helpers import RollingPeriods


END = date(2026, 11, 18)
KEYS = ("weight", "balance", "pattern", "condition", "care")
TITLES = ("체중 변화", "급여·활동", "생활 패턴", "몸 상태", "병원·관리 이력")
QUESTIONS = ("체중 변화", "급여·활동", "생활 패턴", "몸 상태", "병원·관리 이력")


class StatisticsContractTests(RollingPeriods, CareCase):
    def setUp(self):
        super().setUp()
        clock = patch("django.utils.timezone.now", return_value=datetime(2026, 12, 1, 12, tzinfo=ZoneInfo("Asia/Seoul")))
        clock.start()
        self.addCleanup(clock.stop)

    def post_record(self, module, day, clock="12:00", **fields):
        data = record_data(module, occurred_at=f"2026-11-{day:02d}T{clock}", **fields)
        response = self.client.post(reverse("record_new", args=[self.room.pk, module]), data)
        self.assertEqual(response.status_code, 302, response.context["form"].errors if response.context else response.content[:200])
        row = Activity.objects.get(room=self.room, client_key=data["client_key"])
        self.assertEqual(row.status, "done")
        return row

    def normal_records(self):
        for day, weight in ((6, "5"), (11, "5.2"), (18, "5.4"), (28, "9")):
            self.post_record("weight", day, weight=weight)
        for day in (6, 7, 16, 17):
            recent = day >= 12
            self.post_record("meal", day, "09:00" if recent else "08:00", quantity="70" if recent else "60", consumed="50")
            self.post_record("meal", day, "19:00" if recent else "18:00", quantity="50" if recent else "40", consumed="30")
            self.post_record("treat", day, quantity="10", consumed="10")
            self.post_record("walk", day, "09:30" if recent else "09:00", minutes="20" if recent else "30")
            self.post_record("play", day, "09:40" if recent else "09:20", minutes="30" if recent else "20")
            self.post_record("sleep", day, "22:00", minutes="60")
            self.post_record("observation", day, category="appetite", condition="different" if recent else "usual")
        self.post_record("observation", 16, "13:00", category="appetite", condition="different")
        event = self.post_record("observation", 12, category="food_change", condition="unknown", detail="먹이 변경 기록")
        return event

    def fetch(self, **params):
        query = {"days": 7, "end": END.isoformat(), **params}
        url = reverse("overview", args=[self.room.pk])
        response = self.client.get(url, {**query, "format": "json"})
        self.assertEqual(response.status_code, 200)
        result = response.json()["integrated"]
        page = self.client.get(url, query)
        self.assertEqual(page.status_code, 200)
        html = page.content.decode()
        match = re.search(r'<script id="source-chart-data" type="application/json">(.*?)</script>', html, re.S)
        self.assertIsNotNone(match)
        chart = json.loads(match.group(1))
        self.assertEqual([row["key"] for row in result["cards"]], list(KEYS))
        self.assertEqual([row["title"] for row in result["cards"]], list(TITLES))
        for key, title in zip(KEYS, QUESTIONS):
            self.assertIn(f'data-focus="{key}"', html)
            self.assertIn(title, html)
        return {row["key"]: row for row in result["cards"]}, chart, result, html

    def test_five_normal_views_match_independent_totals_and_authenticated_chart_data(self):
        event = self.normal_records()
        cards, chart, result, html = self.fetch()
        self.assertEqual((cards["weight"]["value"], cards["weight"]["change"]), ("5.4", "+0.2 kg"))
        self.assertEqual(cards["weight"]["measurement_date"], "2026-11-18")
        self.assertEqual([n for n in chart["weight"] if n is not None], [5, 5.2, 5.4])
        self.assertIn("11월 6일보다 0.4kg 늘었어요", html)
        self.assertIn(("지난 측정 이후 사료 섭취량", "160"), [(r["label"], r["value"]) for r in cards["weight"]["breakdown"]])
        # Two of seven recorded days on each side: values stay, but no change or advice is stated.
        self.assertEqual((cards["balance"]["value"], cards["balance"]["change"]), ("40", "비교 범위 확인"))
        self.assertEqual(cards["balance"]["summary"], "기록이 적어 아직 비교 전이에요.")
        self.assertEqual(chart["balance"], [["급여량", [100, 10], [120, 10], 130, "g"], ["시간", [40, 60], [40, 60], 100, "분"]])
        self.assertEqual([n for n in chart["act"] if n is not None], [40] * 4)
        self.assertEqual([n for n in chart["eat"] if n is not None], [110, 110, 130, 130])
        self.assertIn("2일/2일", html)
        self.assertIn('평소와 다른 날', html)
        self.assertIn("평소와 다른 날 / 확인한 날", html)
        for hidden in ("첫 기록 시각 비교", "변화 일수 비율", "사료 섭취량", "간식 섭취량", "kcal", "훈련 성공률"):
            self.assertNotIn(hidden, html)
        facts = {r["key"]: r for r in cards["balance"]["chart"]["comparisons"]}
        self.assertEqual((facts["meal_provided_g_observed"]["before"], facts["meal_provided_g_observed"]["recent"]), (100, 120))
        self.assertEqual((facts["meal_provided_g_observed"]["comparable"], facts["meal_provided_g_observed"]["reason"]), (False, "기록한 날이 적어요"))
        self.assertEqual((cards["pattern"]["value"], cards["pattern"]["change"]), ("09:00", "비교 자료 부족"))
        self.assertEqual(chart["times"]["사료 급여"], [540, 1140, 540, 1140])
        meals = next(row for row in chart["pattern_density"] if row["label"] == "사료 급여")
        self.assertEqual(meals["peaks"], [540, 1140])
        self.assertNotIn("2시간별 횟수", html)
        gap = next(r for r in cards["pattern"]["chart"]["comparisons"] if r["key"] == "meal_gaps")
        self.assertEqual((gap["before"], gap["recent"]), (600, 600))
        self.assertEqual((cards["condition"]["value"], cards["condition"]["coverage"]["observed_days"]), ("2", 2))
        self.assertEqual(chart["condition"], {"식욕": "----dd-"})
        self.assertEqual((cards["care"]["value"], cards["care"]["event"]["window_days"]), ("1", 6))
        self.assertEqual(chart["care"], [["2026-11-12", "food_change"]])
        self.assertEqual(cards["care"]["event"]["id"], str(event.pk))
        care = {r["key"]: r for r in cards["care"]["chart"]["comparisons"]}
        self.assertEqual((care["observation:appetite"]["before"], care["observation:appetite"]["recent"]), (0, 100))
        self.assertEqual(len(result["advice"]), 2)
        # Portion advice needs a stated change; observation and weight advice come from their own records.
        self.assertEqual({a["action_key"] for a in result["advice"]}, {"review_observation", "review_weight_measurements"})
        for item in result["advice"]:
            self.assertIn(item["text"], html)
            for proof in item["evidence"]:
                self.assertEqual(self.client.get(proof["url"]).status_code, 200)

    def test_empty_records_keep_five_unknown_views_without_invented_advice(self):
        cards, chart, result, html = self.fetch()
        self.assertTrue(all(c["value"] == "—" and not c["has_data"] for c in cards.values()))
        self.assertEqual(result["advice"], [])
        self.assertEqual(chart["weight"], [None] * 14)
        self.assertEqual(chart["balance"], [])
        self.assertEqual(chart["times"], {})
        self.assertEqual(chart["condition"], {})
        self.assertEqual(chart["care"], [])
        self.assertIn("아직 비교할 기록이 없어요.", html)

    def test_one_module_zero_consumption_and_missing_amount_remain_different(self):
        self.room.module_settings.exclude(key="meal").update(enabled=False)
        self.post_record("meal", 16, "08:00", quantity="100", consumed="0")
        self.post_record("meal", 17, "08:00", quantity="100", consumed="")
        cards, chart, result, _ = self.fetch()
        cmp = {r["key"]: r for r in cards["balance"]["chart"]["comparisons"]}
        self.assertEqual(cmp["meal_consumed_g_observed"]["recent"], 0)
        self.assertIsNone(cmp["meal_consumed_g_observed"]["before"])
        self.assertEqual(chart["eat"], [None] * 11 + [100, 100, None])
        self.assertEqual(cards["pattern"]["coverage"]["meal_interval_days"], 0)
        self.assertTrue(any(x["value"] == "보류" for x in cards["pattern"]["breakdown"]))
        self.assertTrue(all(cards[k]["value"] == "—" for k in ("weight", "condition", "care")))
        self.assertEqual(result["advice"], [])

    def test_period_end_clips_weight_and_cross_midnight_activity(self):
        self.post_record("weight", 18, "23:59", weight="6")
        excluded = self.post_record("weight", 19, "00:00", weight="8")
        later = self.post_record("weight", 28, weight="9")
        self.post_record("walk", 18, "23:50", minutes="30")
        self.post_record("meal", 18, "23:30", quantity="60", consumed="30")
        self.post_record("observation", 18, category="appetite", condition="different")
        self.post_record("observation", 18, category="food_change", condition="unknown", detail="기간 안 변경")
        future_meal = self.post_record("meal", 19, "00:00", quantity="200", consumed="190")
        future_condition = self.post_record("observation", 19, "00:00", category="skin", condition="different")
        future_care = self.post_record("observation", 19, "00:00", category="food_change", condition="unknown", detail="기간 밖 변경")
        cards, chart, result, _ = self.fetch()
        self.assertEqual(cards["weight"]["value"], "6")
        self.assertEqual(chart["act"][-1], 10)
        self.assertEqual(chart["eat"][-1], 60)
        self.assertEqual(cards["pattern"]["value"], "23:30")
        self.assertEqual(chart["times"]["사료 급여"], [1410])
        self.assertEqual(chart["condition"], {"식욕": "------d"})
        self.assertEqual(cards["care"]["value"], "1")
        self.assertEqual(chart["care"], [["2026-11-18", "food_change"]])
        for future in (excluded, later, future_meal, future_condition, future_care):
            self.assertNotIn(str(future.pk), json.dumps(result))
        cards, chart, _, _ = self.fetch(end="2026-11-19")
        self.assertEqual(cards["weight"]["value"], "8")
        self.assertEqual(chart["act"][-2:], [10, 20])

    @staticmethod
    def meal_intake(result):
        detail = next(c for c in result["cards"] if c["key"] == "balance")
        intake = next(r for r in detail["chart"]["comparisons"] if r["key"] == "meal_consumed_g_observed")
        return intake["before"], intake["recent"]

    def test_edit_and_cancel_recalculate_previous_period_and_visible_comparison(self):
        self.post_record("meal", 7, quantity="100", consumed="80")
        old = self.post_record("meal", 6, quantity="100", consumed="80")
        for day in (16, 17):
            self.post_record("meal", day, quantity="120", consumed="80")
        old_values = record_data("meal", occurred_at="2026-11-06T12:00", quantity="60", consumed="40", version=old.version, client_key=str(old.client_key))
        response = self.client.post(reverse("record_edit", args=[self.room.pk, old.pk]), old_values)
        self.assertEqual(response.status_code, 302)
        _, chart, result, _ = self.fetch()
        self.assertEqual(chart["balance"][0][1:3], [[80], [120]])
        self.assertEqual(self.meal_intake(result), (60, 80))
        self.assertNotIn("review_food_portion_meal", [x["action_key"] for x in result["advice"]])
        old.refresh_from_db()
        response = self.client.post(reverse("record_cancel", args=[self.room.pk, old.pk]), {"version": old.version, "reason": "잘못 입력한 기록"})
        self.assertEqual(response.status_code, 302)
        _, chart, result, _ = self.fetch()
        self.assertEqual(chart["balance"][0][1:3], [[100], [120]])
        self.assertEqual(self.meal_intake(result), (80, 80))
        self.assertNotIn(str(old.pk), result["evidence_ids"])

    def test_room_timezone_drives_record_boundary_and_first_time(self):
        self.room.timezone = "America/New_York"
        self.room.save(update_fields=["timezone"])
        self.post_record("meal", 18, "23:30", quantity="100", consumed="80")
        self.post_record("meal", 19, "00:15", quantity="100", consumed="60")
        cards, chart, _, _ = self.fetch()
        self.assertEqual(cards["pattern"]["value"], "23:30")
        self.assertEqual(chart["times"]["사료 급여"], [1410])
        self.assertEqual(chart["eat"][-1], 100)

    def test_conflicting_observations_keep_unknown_dates_and_do_not_duplicate_advice(self):
        for state in ("usual", "different", "different"):
            self.post_record("observation", 16, category="appetite", condition=state)
        self.post_record("observation", 17, category="appetite", condition="unknown", detail="관찰하지 못함")
        cards, chart, result, _ = self.fetch()
        self.assertEqual(cards["condition"]["value"], "1")
        self.assertEqual(cards["condition"]["coverage"]["observed_days"], 1)
        self.assertEqual(chart["condition"], {"식욕": "----x--"})
        self.assertEqual([a["action_key"] for a in result["advice"]], ["review_observation"])

    def test_nine_single_meal_dates_never_invent_a_meal_interval(self):
        self.room.species = "cat"
        self.room.save(update_fields=["species"])
        for day in range(10, 19):
            self.post_record("meal", day, "08:15", quantity="50", consumed="40")
        cards, chart, result, html = self.fetch(days=30)
        self.assertEqual(cards["pattern"]["value"], "08:15")
        self.assertEqual(cards["pattern"]["coverage"]["meal_interval_days"], 0)
        self.assertEqual(chart["times"]["사료 급여"], [495] * 9)
        self.assertTrue(any(r["value"] == "보류" for r in cards["pattern"]["breakdown"]))
        self.assertEqual(result["advice"], [])
        self.assertNotIn("하루에 두 번 이상 사료 급여 시각을 남기면 볼 수 있어요.", html)

    def test_multiple_pets_and_households_cannot_mix_report_or_evidence(self):
        self.post_record("weight", 18, weight="5.4")
        form = RoomForm({"name": "같은 보호자의 다른 반려동물", "species": "cat", "timezone": "Asia/Seoul", "use_defaults": "on"})
        self.assertTrue(form.is_valid())
        second = services.create_room(self.owner_user, form)
        owner = second.members.get(role="owner")
        another = Activity.objects.create(room=second, author=owner, module="weight", status="done", occurred_at=datetime(2026, 11, 18, 12, tzinfo=ZoneInfo("Asia/Seoul")), payload={"weight": "3.1", "unit": "kg"})
        foreign = Activity.objects.create(room=self.other_room, author=self.other_room.members.get(role="owner"), module="weight", status="done", occurred_at=another.occurred_at, payload={"weight": "12", "unit": "kg"})
        cards, _, result, html = self.fetch()
        self.assertEqual(cards["weight"]["value"], "5.4")
        for row in (another, foreign):
            self.assertNotIn(str(row.pk), json.dumps(result))
            self.assertNotIn(str(row.pk), html)
        second_response = self.client.get(reverse("overview", args=[second.pk]), {"end": END.isoformat(), "format": "json"})
        self.assertEqual(second_response.status_code, 200)
        self.assertEqual(second_response.json()["integrated"]["cards"][0]["value"], "3.1")
        for name, args in (("overview", [self.other_room.pk]), ("record_detail", [self.other_room.pk, foreign.pk]), ("record_detail", [self.room.pk, foreign.pk])):
            self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 404)
        guest = self.client_for(self.guest)
        private = self.post_record("medication", 18)
        restricted = guest.get(reverse("overview", args=[self.room.pk]), {"end": END.isoformat(), "format": "json"})
        self.assertEqual(restricted.status_code, 200)
        self.assertNotIn(str(private.pk), restricted.content.decode())
        self.assertEqual(guest.get(reverse("record_detail", args=[self.room.pk, private.pk])).status_code, 403)


class StatisticsPresentationTests(CareCase):
    def test_custom_period_contains_grams_and_attempts_without_percentages(self):
        self.make("meal", quantity="32", consumed="9", product=str(self.product.pk))
        self.make("training", skill="앉아", attempts="10", successes="7")
        day = timezone.localdate()
        query = {"start": (day - timedelta(days=10)).isoformat(), "end": day.isoformat()}
        for key, label in (("meal", "32"), ("training", "10/7")):
            response = self.client.get(reverse("statistics", args=[self.room.pk, key]), query)
            self.assertContains(response, label)
            for hidden in ("kcal", "열량", "훈련 성공률", "70%", "섭취량"):
                self.assertNotContains(response, hidden)


    def test_previous_measurement_grid_and_calendar_labels_do_not_change_values(self):
        now = datetime(2026, 12, 17, 12, tzinfo=ZoneInfo("Asia/Seoul"))
        with patch("django.utils.timezone.now", return_value=now):
            self.make("weight", occurred_at="2026-12-13T07:00", weight="5.3")
            self.make("meal", occurred_at="2026-12-15T09:00", quantity="60", consumed="40")
            self.make("meal", occurred_at="2026-12-15T18:00", quantity="50", consumed="32")
            self.make("weight", occurred_at="2026-12-16T20:00", weight="5.7")
            response = self.client.get(reverse("overview", args=[self.room.pk]), {"days": 7, "end": "2026-12-16"})
        report = response.context["report"]
        self.assertEqual(report["period_note"], "지난주도 수요일까지만 비교해요.")
        self.assertContains(response, '<p class="ev-context-title">지난 측정 이후</p>', html=True)
        self.assertContains(response, '<dt>사료 급여량</dt> <dd>110g</dd>', html=True)
        self.assertNotContains(response, '사료 섭취량')
        self.assertContains(response, '<th scope="col" class="recent">12/16<small>수</small></th>', html=True)
        self.assertContains(response, '<i class="before"></i>지난주 <i class="recent"></i>이번 주', html=True)
        legends = re.findall(r'<p class="ev-grid-key">(.*?)</p>', response.content.decode(), re.S)
        self.assertTrue(legends)
        for legend in legends:
            self.assertNotIn(report["period_note"], legend)
            self.assertNotIn(" · ", legend)
        self.assertEqual(report["daily_grid"]["rows"]["meal_g"]["values"][date(2026, 12, 15)], "110")
        self.assertNotIn("meal_eaten", report["daily_grid"]["rows"])

    def test_record_dialog_uses_room_and_csrf_without_loading_the_sidebar(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        url = reverse("record_entry", args=[self.room.pk, "weight"])
        with CaptureQueriesContext(connection) as full:
            self.assertEqual(self.client.get(url).status_code, 200)
        with CaptureQueriesContext(connection) as modal:
            response = self.client.get(url, HTTP_X_TAILY_DIALOG="1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-Taily-Fragment"], "input-form")
        self.assertContains(response, self.room.name)
        self.assertContains(response, 'name="csrfmiddlewaretoken"')
        sidebar = 'ORDER BY "care_membership"."joined_at"'
        self.assertTrue(any(sidebar in row["sql"] for row in full))
        self.assertFalse(any(sidebar in row["sql"] for row in modal))
        self.assertLess(len(modal), len(full))

    def test_daily_grid_only_queries_modules_that_can_contribute(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from care.reporting.daily_grid import recent_days

        now = datetime(2026, 12, 17, 12, tzinfo=ZoneInfo("Asia/Seoul"))
        with patch("django.utils.timezone.now", return_value=now):
            self.make("meal", occurred_at="2026-12-15T09:00", quantity="40", consumed="20")
            self.make("environment", occurred_at="2026-12-15T11:00")
            with CaptureQueriesContext(connection) as queries:
                grid = recent_days(self.owner, date(2026, 12, 16))
        activity = [row["sql"] for row in queries if 'FROM "care_activity"' in row["sql"]]
        self.assertTrue(activity)
        self.assertFalse(any("'environment'" in sql for sql in activity))
        self.assertEqual(grid["rows"]["meal_g"]["values"][date(2026, 12, 15)], "40")
