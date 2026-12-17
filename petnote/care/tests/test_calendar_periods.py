"""Calendar week and month comparison periods."""
from datetime import date, datetime, time, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.test import SimpleTestCase
from django.urls import reverse

from care.demo_fixtures import record_data
from care.models import Activity
from care.reporting import periods
from care.reporting.module_reports import build_report

from .test_functional import CareCase

TZ = ZoneInfo("Asia/Seoul")


class PeriodRuleTests(SimpleTestCase):
    def check(self, mode, end, today, expected):
        p = periods.period(mode, end, today)
        self.assertEqual((p.start, p.end, p.previous_start, p.previous_end, p.current_name, p.previous_name),
                         expected)
        return p

    def test_week_in_progress_is_cut_to_the_same_weekday(self):
        p = self.check(7, date(2026, 12, 7), date(2026, 12, 8),
                       (date(2026, 12, 7), date(2026, 12, 7), date(2026, 11, 30), date(2026, 11, 30), "이번 주", "지난주"))
        self.assertEqual(p.note, "지난주도 월요일까지만 비교해요.")

    def test_on_monday_the_finished_week_is_shown_whole(self):
        p = self.check(7, date(2026, 12, 6), date(2026, 12, 7),
                       (date(2026, 11, 30), date(2026, 12, 6), date(2026, 11, 23), date(2026, 11, 29), "지난주", "2주 전"))
        self.assertEqual(p.note, "")

    def test_month_in_progress_is_cut_to_the_same_day(self):
        p = self.check(30, date(2026, 12, 7), date(2026, 12, 8),
                       (date(2026, 12, 1), date(2026, 12, 7), date(2026, 11, 1), date(2026, 11, 7), "이번 달", "지난달"))
        self.assertEqual(p.note, "지난달도 7일까지만 비교해요.")

    def test_month_after_a_shorter_month_says_the_lengths_differ(self):
        p = self.check(30, date(2027, 3, 31), date(2027, 4, 1),
                       (date(2027, 3, 1), date(2027, 3, 31), date(2027, 2, 1), date(2027, 2, 28), "지난달", "2달 전"))
        self.assertIn("28일·31일", p.note)

    def test_finished_short_month_still_says_the_previous_month_was_cut(self):
        p = self.check(30, date(2027, 2, 28), date(2027, 3, 1),
                       (date(2027, 2, 1), date(2027, 2, 28), date(2027, 1, 1), date(2027, 1, 28), "지난달", "2달 전"))
        self.assertEqual(p.note, "2달 전도 28일까지만 비교해요.")

    def test_month_crosses_the_year(self):
        self.check(30, date(2027, 1, 4), date(2027, 1, 5),
                   (date(2027, 1, 1), date(2027, 1, 4), date(2026, 12, 1), date(2026, 12, 4), "이번 달", "지난달"))

    def test_ninety_days_stay_rolling(self):
        self.check(90, date(2026, 12, 7), date(2026, 12, 8),
                   (date(2026, 9, 9), date(2026, 12, 7), date(2026, 6, 11), date(2026, 9, 8), "최근 90일", "그 전 90일"))

    def test_enough_days_needs_two_days_and_half_the_period(self):
        cases = [((1, 1), False), ((2, 2), True), ((3, 7), False), ((4, 7), True),
                 ((14, 30), False), ((15, 30), True), ((2, 3), True), ((1, 3), False),
                 ((44, 90), False), ((45, 90), True), ((14, 28), True), ((15, 31), False), ((16, 31), True)]
        for (recorded, length), expected in cases:
            self.assertIs(periods.enough_days(recorded, length), expected, (recorded, length))

    def test_particles(self):
        self.assertEqual([periods.with_and(n) for n in ("지난주", "지난달", "그 전 90일", "2주 전")],
                         ["지난주와", "지난달과", "그 전 90일과", "2주 전과"])


class CalendarReportTests(CareCase):
    END = date(2026, 11, 18)  # Wednesday

    def setUp(self):
        super().setUp()
        clock = patch("django.utils.timezone.now", return_value=datetime(2026, 11, 19, 12, tzinfo=TZ))
        clock.start()
        self.addCleanup(clock.stop)

    def record(self, module, day, **payload):
        return Activity.objects.create(room=self.room, author=self.owner, module=module, status="done",
                                       occurred_at=datetime.combine(day, time(12), TZ), payload=payload)

    def test_week_compares_monday_to_wednesday_and_skips_the_gap(self):
        before = self.record("meal", date(2026, 11, 10), quantity=100, unit="g")
        self.record("meal", date(2026, 11, 13), quantity=900, unit="g")
        self.record("meal", date(2026, 11, 14), unit="g")
        recent = self.record("meal", date(2026, 11, 17), quantity=120, unit="g")
        self.record("water", date(2026, 11, 12), kind="replace")
        report = build_report(self.owner, 7, end=self.END)
        self.assertEqual((report["previous_start"], report["previous_end"], report["start"]),
                         (date(2026, 11, 9), date(2026, 11, 11), date(2026, 11, 16)))
        self.assertEqual((report["current_name"], report["previous_name"]), ("이번 주", "지난주"))
        meal = next(m for m in report["measurements"] if m["key"] == "meal_provided_g")
        self.assertEqual(meal["before"]["ids"], [str(before.pk)])
        self.assertEqual(meal["recent"]["ids"], [str(recent.pk)])
        self.assertEqual(meal["quality"]["missing_records"], 0)
        self.assertNotIn("2026-11-13", [v["date"].isoformat() for v in meal["values"]])
        water = next(c for c in report["counts"] if c["module"] == "water")
        self.assertEqual((water["before"], water["recent"], water["has_data"]), (0, 0, False))
        self.assertEqual(report["integrated"]["coverage"]["records"], 2)
        self.assertEqual(report["integrated"]["coverage"]["automatic_records"], 0)

    def balance(self):
        return next(c for c in build_report(self.owner, 7, end=self.END)["integrated"]["cards"] if c["key"] == "balance")

    def test_one_day_each_side_states_no_change(self):
        self.record("meal", date(2026, 11, 10), quantity=60, unit="g")
        self.record("meal", date(2026, 11, 17), quantity=200, unit="g")
        card = self.balance()
        finding = next(f for f in card["findings"] if f["key"] == "meal_provided_g_observed")
        self.assertEqual((finding["change"], finding["reason"]), ("insufficient", "기록한 날이 적어요"))
        self.assertEqual(card["summary"], "기록이 적어 아직 비교 전이에요.")
        self.assertNotIn("증가", card["summary"])

    def test_one_short_side_or_many_records_on_one_day_state_no_change(self):
        for day in (date(2026, 11, 9), date(2026, 11, 10)):
            self.record("meal", day, quantity=60, unit="g")
        for hour in range(3):
            self.record("meal", date(2026, 11, 17), quantity=200, unit="g")
        card = self.balance()
        finding = next(f for f in card["findings"] if f["key"] == "meal_provided_g_observed")
        self.assertEqual(finding["change"], "insufficient")
        self.assertEqual(card["summary"], "기록이 적어 아직 비교 전이에요.")
        self.assertEqual((comparison_days := next(c for c in card["chart"]["comparisons"] if c["key"] == "meal_provided_g_observed"))["before_days"], 2)
        self.assertEqual(comparison_days["recent_days"], 1)
        comparison = next(c for c in card["chart"]["comparisons"] if c["key"] == "meal_provided_g_observed")
        self.assertEqual((comparison["before"], comparison["recent"]), (60, 600))

    def test_module_detail_holds_back_the_difference_too(self):
        self.record("meal", date(2026, 11, 10), quantity=60, unit="g")
        self.record("meal", date(2026, 11, 17), quantity=200, unit="g")
        meal = next(m for m in build_report(self.owner, 7, end=self.END, module="meal", card_only=True)["measurements"]
                    if m["key"] == "meal_provided_g")
        self.assertEqual((meal["change"]["available"], meal["change"]["reason"]), (False, "기록한 날이 적어요"))
        self.assertEqual((meal["before"]["text"], meal["recent"]["text"]), ("60", "200"))

    def test_two_of_three_days_each_side_states_the_change(self):
        for day in (date(2026, 11, 9), date(2026, 11, 10)):
            self.record("meal", day, quantity=60, unit="g")
        for day in (date(2026, 11, 16), date(2026, 11, 17)):
            self.record("meal", day, quantity=200, unit="g")
        finding = next(f for f in self.balance()["findings"] if f["key"] == "meal_provided_g_observed")
        self.assertEqual(finding["change"], "increase")

    def test_overview_buttons_use_period_names(self):
        self.client.force_login(self.owner_user)
        response = self.client.get(reverse("overview", args=[self.room.pk]), {"days": 7, "end": self.END})
        self.assertContains(response, 'aria-current="page">이번 주</a>', count=1)
        self.assertContains(response, "지난주와 비교")


class LiveOverviewTests(CareCase):
    def test_condition_evidence_tracks_measured_water_only(self):
        from care.reporting.daily_grid import card_grid
        with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 17, 19, tzinfo=TZ)):
            self.make("water", occurred_at="2026-12-17T16:30", kind="refill", amount="800", unit="ml")
            self.make("water", occurred_at="2026-12-17T16:40", kind="replace", amount="5000", unit="ml")
            measured = self.make("drink", occurred_at="2026-12-17T17:00", amount="0.25", unit="l")
            second = self.make("drink", occurred_at="2026-12-17T17:05", amount="50", unit="ml")
            response = self.client.get(reverse("overview", args=[self.room.pk]))
        report = response.context["report"]
        card = next(c for c in report["integrated"]["cards"] if c["key"] == "condition")
        self.assertCountEqual(card["evidence_ids"], [str(measured.pk), str(second.pk)])
        self.assertIn("drink", card["coverage"]["modules"])
        self.assertEqual(card["signals"][0]["recent"], 300)
        self.assertEqual(card_grid(report["daily_grid"], "condition", report)["rows"][0]["cells"][-1]["text"], "300")
        self.assertContains(response, "<span>음수량</span><b>250mL</b>")
        self.assertContains(response, "<span>음수량</span><b>50mL</b>")

    def test_same_day_meal_and_treat_totals_and_counts(self):
        with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 17, 19, tzinfo=TZ)):
            day = date(2026, 12, 17)
            self.make("meal", occurred_at="2026-12-17T08:10", quantity="50", consumed="40")
            self.make("treat", occurred_at="2026-12-17T15:30", quantity="10", consumed="0")
            self.make("treat", occurred_at="2026-12-17T11:05", quantity="5", consumed="3")
            rows = self.client.get(reverse("overview", args=[self.room.pk])).context["report"]["daily_grid"]["rows"]
        self.assertNotIn("meal_eaten", rows)
        self.assertNotIn("treat_eaten", rows)
        for key, expected in {"meal_g": "50", "treat_g": "15", "count_treat": "2회", "count_meal": "1회"}.items():
            self.assertEqual(rows[key]["values"][day], expected)

    def test_day_shows_recent_activities_first(self):
        from care.presentation.timeline import day_entries
        with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 17, 19, tzinfo=TZ)):
            latest = self.make("meal", occurred_at="2026-12-17T18:40", quantity="25")
            earlier = self.make("meal", occurred_at="2026-12-17T07:10", quantity="30")
            result = day_entries(self.owner, date(2026, 12, 17))
        entries = [item for group in result["groups"] for item in group["items"]]
        self.assertEqual([entry["record_id"] for entry in entries[:2]], [latest.pk, earlier.pk])
        self.assertEqual(result["record_count"], 2)

    def test_edit_today_is_visible_once_to_both_members(self):
        today = date(2026, 12, 17)
        with patch("django.utils.timezone.now", return_value=datetime.combine(today, time(12), TZ)):
            row = self.make("meal", occurred_at=f"{today}T08:00", quantity="50")
            url = reverse("overview", args=[self.room.pk])
            original = self.client.get(url).context["report"]
            self.assertEqual(original["daily_grid"]["rows"]["count_meal"]["values"][today], "1회")
            data = record_data("meal", occurred_at=f"{today}T10:00", quantity="50",
                               version=row.version, client_key=str(row.client_key))
            result = self.client.post(reverse("record_edit", args=[self.room.pk, row.pk]), data)
            self.assertEqual(result.status_code, 302)
            for user in (self.owner_user, self.member_user):
                self.client.force_login(user)
                report = self.client.get(url).context["report"]
                grid = report["daily_grid"]["rows"]
                self.assertEqual(grid["count_meal"]["values"][today], "1회")
                self.assertEqual(grid["meal_g"]["values"][today], "50")
                self.assertEqual(report["record_count"], 1)
                self.assertEqual(report["integrated"]["evidence_ids"], [str(row.pk)])
                self.assertEqual(self.client.get(url, {"format": "json"}).json()["integrated"]["coverage"]["records"], 1)

    def test_week_ends_at_same_local_time_and_keeps_full_daily_history(self):
        with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 17, 12, tzinfo=TZ)):
            self.make("meal", occurred_at="2026-12-10T12:00", quantity="40")
            late = self.make("meal", occurred_at="2026-12-10T12:01", quantity="70")
            self.make("meal", occurred_at="2026-12-17T10:00", quantity="50")
            url = reverse("overview", args=[self.room.pk])
            report = self.client.get(url).context["report"]
            metric = next(m for m in report["measurements"] if m["key"] == "meal_provided_g")
            self.assertEqual((metric["before"]["total"], metric["recent"]["total"]), (40, 50))
            self.assertNotIn(str(late.pk), report["integrated"]["evidence_ids"])
            self.assertEqual(report["daily_grid"]["rows"]["meal_g"]["values"][date(2026, 12, 10)], "110")
            past = self.client.get(url, {"end": "2026-12-10"}).context["report"]
            self.assertEqual(past["record_count"], 2)


class StatisticsModeTests(CareCase):
    def test_same_days_keep_the_chosen_week_or_month(self):
        # 2027-02-01 is a Monday, so on the 2nd both "this week" and "this month" are that one day.
        with patch("django.utils.timezone.now", return_value=datetime(2027, 2, 2, 12, tzinfo=TZ)):
            self.client.force_login(self.owner_user)
            url = reverse("statistics", args=[self.room.pk, "meal"])
            query = {"start": "2027-02-01", "end": "2027-02-01"}
            week = self.client.get(url, {**query, "mode": 7}).context["report"]
            month = self.client.get(url, {**query, "mode": 30}).context["report"]
        self.assertEqual(week["previous_start"], date(2027, 1, 25))
        self.assertEqual(month["previous_start"], date(2027, 1, 1))


    def test_historical_calendar_link_keeps_comparison(self):
        self.client.force_login(self.owner_user)
        url = reverse("statistics", args=[self.room.pk, "meal"])
        with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 8, 12, tzinfo=TZ)):
            query = {"start": "2026-11-16", "end": "2026-11-18", "mode": 7}
            response = self.client.get(url, query)
            self.assertEqual(response.status_code, 200)
            report = response.context["report"]
            self.assertEqual((report["previous_start"], report["previous_end"]),
                             (date(2026, 11, 9), date(2026, 11, 11)))
            self.assertIsNotNone(response.context["comparison"])
            response = self.client.get(url, {**query, "mode": "9" * 5000})
            self.assertEqual(response.status_code, 200)


class RecordDayGroupTests(CareCase):
    def test_category_list_groups_by_day_with_whole_day_totals(self):
        tz = TZ
        day = date(2026, 12, 3)
        for hour, grams in ((8, 60), (18, 65)):
            Activity.objects.create(room=self.room, author=self.owner, module="meal", status="done",
                                    occurred_at=datetime.combine(day, time(hour), tz), payload={"quantity": grams, "unit": "g"})
        Activity.objects.create(room=self.room, author=self.owner, module="drink", status="done",
                                occurred_at=datetime.combine(day, time(9), tz), payload={ "amount": 250, "unit": "ml"})
        Activity.objects.create(room=self.room, author=self.owner, module="meal", status="done",
                                occurred_at=datetime.combine(day - timedelta(days=1), time(8), tz), payload={"quantity": 70, "unit": "g"})
        self.client.force_login(self.owner_user)
        response = self.client.get(reverse("records", args=[self.room.pk]), {"category": "nutrition"})
        days = response.context["record_days"]
        self.assertEqual([g["date"] for g in days], [day, day - timedelta(days=1)])
        self.assertEqual(days[0]["label"], "12월 3일 (목)")
        self.assertIn("사료 급여 2회 125g", days[0]["summary"])
        self.assertIn("음수량 1회 250mL", days[0]["summary"])
        self.assertContains(response, "12월 3일 (목)")
        self.assertNotContains(response, 'class="record-table-head"')


class DailyGridTests(CareCase):
    def test_two_weeks_show_written_values_and_leave_missing_days_empty(self):
        from care.reporting.daily_grid import card_grid, recent_days
        end = date(2026, 12, 7)
        with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 8, 12, tzinfo=TZ)):
            for day, grams, hour in ((date(2026, 12, 7), 60, 8), (date(2026, 12, 7), 65, 18), (date(2026, 11, 30), 70, 7)):
                Activity.objects.create(room=self.room, author=self.owner, module="meal", status="done",
                                        occurred_at=datetime.combine(day, time(hour), TZ), payload={"quantity": grams, "unit": "g"})
            Activity.objects.create(room=self.room, author=self.owner, module="weight", status="done",
                                    occurred_at=datetime.combine(end, time(9), TZ), payload={"weight": "8.36", "unit": "kg"})
            grid = recent_days(self.owner, end)
        self.assertEqual(len(grid["dates"]), 14)
        report = {"previous_start": date(2026, 11, 30), "previous_end": date(2026, 11, 30), "start": end, "end": end}
        balance = card_grid(grid, "balance", report)
        meal = next(r for r in balance["rows"] if r["label"] == "사료 급여량 (g)")
        by_day = dict(zip([d["date"] for d in balance["days"]], meal["cells"]))
        self.assertEqual((by_day[end]["text"], by_day[end]["side"]), ("125", "recent"))
        self.assertEqual((by_day[date(2026, 11, 30)]["text"], by_day[date(2026, 11, 30)]["side"]), ("70", "before"))
        self.assertEqual(by_day[date(2026, 12, 3)]["text"], "")
        weight = card_grid(grid, "weight", report)["rows"][0]["cells"][-1]["text"]
        self.assertEqual(weight, "8.36")
        pattern = card_grid(grid, "pattern", report)
        self.assertEqual(pattern["rows"][0]["cells"][-1]["text"], "2회")
        self.assertIsNone(card_grid(grid, "care", report))

    def test_long_activity_and_rest_enter_first_day_after_short_civil_day(self):
        from care.reporting.daily_grid import recent_days
        zone = ZoneInfo("America/New_York")
        self.room.timezone = str(zone)
        self.room.save(update_fields=["timezone"])
        self.owner.room = self.room
        first = date(2026, 3, 9)
        for module, days in (("walk", 1), ("sleep", 3)):
            start = datetime.combine(first - timedelta(days=days + 1), time(23, 45), zone)
            payload = {"minutes": days * 1440}
            if module == "sleep":
                payload["kind"] = "rest"
            Activity.objects.create(room=self.room, author=self.owner, module=module, status="done",
                                    occurred_at=start, payload=payload)
        end = first + timedelta(days=13)
        with patch("django.utils.timezone.now", return_value=datetime(2026, 3, 23, 12, tzinfo=zone)):
            grid = recent_days(self.owner, end)
            for key in ("activity_min", "rest_min"):
                self.assertEqual(grid["rows"][key]["values"], {first: "45"})
            report = build_report(self.owner, end=end, period_start=first + timedelta(days=7),
                                  integrated_only=True)
            card = next(c for c in report["integrated"]["cards"] if c["key"] == "balance")
            self.assertEqual({f["key"] for f in card["findings"] if f["key"] in ("rest_time", "activity_total")},
                             {"activity_total", "rest_time"})

    def test_sleep_grid_merges_intervals_and_splits_midnight(self):
        from care.reporting.daily_grid import recent_days
        end = date(2026, 12, 7)
        before = end - timedelta(days=1)
        with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 8, 12, tzinfo=TZ)):
            for start, finish, minutes in (
                (datetime.combine(before, time(23, 30), TZ), datetime.combine(end, time(1, 30), TZ), 120),
                (datetime.combine(end, time(1), TZ), datetime.combine(end, time(2), TZ), 60),
            ):
                Activity.objects.create(room=self.room, author=self.owner, module="sleep", status="done",
                                        occurred_at=start, ended_at=finish, payload={"minutes": minutes})
            grid = recent_days(self.owner, end)
        self.assertEqual(grid["rows"]["rest_min"]["values"], {before: "30", end: "120"})

    def test_daily_count_excludes_scheduled_time(self):
        from care.reporting.daily_grid import recent_days
        end = date(2026, 12, 7)
        with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 8, 12, tzinfo=TZ)):
            for hour, basis in ((6, "scheduled"), (10, "actual")):
                Activity.objects.create(room=self.room, author=self.owner, module="meal", status="done",
                    occurred_at=datetime.combine(end, time(hour), TZ),
                    payload={"quantity": 30, "unit": "g", "_provenance": {"source": "observed", "time_basis": basis}})
            grid = recent_days(self.owner, end)
        self.assertEqual(grid["rows"]["count_meal"]["values"][end], "1회")

    def test_grid_includes_interval_crossing_first_day_and_merges_activity(self):
        from care.reporting.daily_grid import recent_days
        end = date(2026, 12, 7)
        first = end - timedelta(days=13)
        with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 8, 12, tzinfo=TZ)):
            for module, start, finish, minutes in (
                ("sleep", datetime.combine(first - timedelta(days=1), time(23, 30), TZ), datetime.combine(first, time(1), TZ), 90),
                ("walk", datetime.combine(end, time(8), TZ), datetime.combine(end, time(9), TZ), 60),
                ("play", datetime.combine(end, time(8, 30), TZ), datetime.combine(end, time(9, 30), TZ), 60),
            ):
                Activity.objects.create(room=self.room, author=self.owner, module=module, status="done",
                                        occurred_at=start, ended_at=finish, payload={"minutes": minutes})
            grid = recent_days(self.owner, end)
        self.assertEqual(grid["rows"]["rest_min"]["values"], {first: "60"})
        self.assertEqual(grid["rows"]["activity_min"]["values"], {end: "90"})
