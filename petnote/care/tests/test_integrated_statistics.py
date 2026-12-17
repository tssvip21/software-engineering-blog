"""Integrated decisions against real records, permissions and comparison windows."""
import json
from datetime import date, datetime, time, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from care.models import Activity, RoutineRun
from care.reporting.integrated import build_integrated
from care.reporting.module_reports import build_report
from care.reporting.stats import get_statistics, routine_schedule

from .test_functional import CareCase


TZ = ZoneInfo("Asia/Seoul")
END = date(2026, 11, 18)
NOW = datetime(2026, 12, 1, 12, tzinfo=TZ)
# Four of seven days on each side: enough recorded days to state a change.
OLD_DAYS = tuple(date(2026, 11, d) for d in (6, 7, 8, 9))
NEW_DAYS = tuple(date(2026, 11, d) for d in (15, 16, 17, 18))


class IntegratedStatisticsTests(CareCase):
    def setUp(self):
        super().setUp()
        clock = patch("django.utils.timezone.now", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)

    def record(self, module, day, *, hour=12, minute=0, room=None, author=None,
               status="done", ended=None, nutrition=None, **payload):
        return Activity.objects.create(room=room or self.room, author=author or self.owner,
                                       module=module, occurred_at=datetime.combine(day, time(hour, minute), TZ),
                                       ended_at=ended, payload=payload, nutrition=nutrition or {}, status=status)

    def report(self, **kwargs):
        # These cases check card logic on a fixed seven-day pair (11.05-11.11 against 11.12-11.18).
        # Calendar week boundaries are covered in test_calendar_periods.
        kwargs.setdefault("period_start", END - timedelta(days=6))
        return build_report(kwargs.pop("member", self.owner), end=END, **kwargs)

    def result(self, **kwargs):
        return self.report(**kwargs)["integrated"]

    def card(self, key, **kwargs):
        return next(c for c in self.result(**kwargs)["cards"] if c["key"] == key)

    def food_periods(self, *, old_quantity=100, quantity=100, old_eaten=80, eaten=80):
        for day in OLD_DAYS:
            self.record("meal", day, quantity=old_quantity, consumed=old_eaten, unit="g", food_name="사료")
        for day in NEW_DAYS:
            self.record("meal", day, quantity=quantity, consumed=eaten, unit="g", food_name="사료")

    def test_contract_has_five_cards_and_only_serializable_evidenced_points(self):
        a = self.record("weight", END, weight="8.1", unit="kg")
        result = self.result()
        self.assertEqual([c["title"] for c in result["cards"]], ["체중 변화", "급여·활동", "생활 패턴", "몸 상태", "병원·관리 이력"])
        json.dumps(result, ensure_ascii=False)
        p = result["cards"][0]["series"][0]
        self.assertEqual((p["value"], p["unit"], p["ids"]), (8.1, "kg", [str(a.pk)]))
        self.assertEqual(result["advice"], [])

    def test_historical_end_cannot_return_november_28_weight_or_bcs(self):
        self.record("weight", date(2026, 11, 1), weight="8", unit="kg", bcs="4", bcs_by="guardian")
        valid = self.record("weight", date(2026, 11, 18), weight="8.2", unit="kg")
        future = self.record("weight", date(2026, 11, 28), weight="12", unit="kg", bcs="9", bcs_by="vet")
        report = self.report()
        self.assertEqual(report["latest_weight"]["date"].date(), END)
        self.assertEqual(report["latest_weight"]["text"], "8.2")
        self.assertEqual(report["bcs_card"]["score"], 4)
        card = report["integrated"]["cards"][0]
        self.assertEqual(card["value"], "8.2")
        self.assertIn(str(valid.pk), card["evidence_ids"])
        self.assertNotIn(str(future.pk), json.dumps(report["integrated"]))

    def test_permissions_and_disabled_modules_apply_to_all_cross_module_evidence(self):
        private = self.record("medication", END, routine_title="개인 투약", result="given")
        disabled = self.record("weight", END, weight="8", unit="kg")
        foreign = self.record("observation", END, room=self.other_room,
                              category="skin", condition="different", detail="다른 개체")
        self.room.module_settings.filter(key="weight").update(enabled=False)
        result = self.result(member=self.guest, records=[private, disabled, foreign])
        text = json.dumps(result, ensure_ascii=False)
        for row in (private, disabled, foreign):
            self.assertNotIn(str(row.pk), text)
        self.assertNotIn("개인 투약", text)
        self.assertEqual(result["advice"], [])

    def test_standalone_entry_rechecks_current_permission(self):
        report = {"start": END-timedelta(days=6), "end": END, "days": 7, "enabled": {"weight"}}
        self.owner.__class__.objects.filter(pk=self.owner.pk).update(active=False)
        from django.core.exceptions import PermissionDenied
        with self.assertRaises(PermissionDenied):
            build_integrated(self.owner, report)

    def test_automatic_provisions_are_separate_and_never_actual_health_or_time(self):
        auto = {"source": "automatic", "time_basis": "scheduled"}
        feed = self.record("meal", END, quantity=100, consumed=100, unit="g", _provenance=auto)
        weight = self.record("weight", END, weight=12, unit="kg", _provenance=auto)
        observation = self.record("observation", END, category="energy", condition="different", _provenance=auto)
        medicine = self.record("medication", END, routine_title="예정약", result="given", _provenance=auto)
        result = self.report()
        self.assertFalse(next(m for m in result["measurements"] if m["key"] == "weight")["has_any"])
        cards = {c["key"]: c for c in result["integrated"]["cards"]}
        self.assertFalse(cards["weight"]["has_data"])
        self.assertFalse(cards["condition"]["has_data"])
        self.assertFalse(cards["care"]["has_data"])
        self.assertFalse(cards["pattern"]["has_data"])
        self.assertIn(str(feed.pk), cards["balance"]["evidence_ids"])
        self.assertTrue(any("자동 " in x["label"] for x in cards["balance"]["breakdown"]))
        for row in (weight, observation, medicine):
            self.assertNotIn(str(row.pk), result["integrated"]["evidence_ids"])
        self.assertEqual(result["integrated"]["advice"], [])

    def test_source_switch_cannot_be_presented_as_real_food_change(self):
        for day in (date(2026, 11, 6), date(2026, 11, 7)):
            self.record("meal", day, quantity=100, unit="g")
        for day in (date(2026, 11, 16), date(2026, 11, 17)):
            self.record("meal", day, quantity=200, unit="g", _provenance={"source": "automatic", "time_basis": "scheduled"})
        card = self.card("balance")
        self.assertTrue(all(not f["comparable"] for f in card["findings"]))
        self.assertNotEqual(card["change"], "양의 변화")

    def test_food_leftovers_from_more_offered_have_distinct_action(self):
        self.food_periods(quantity=120)
        advice = self.result()["advice"]
        self.assertIn("review_food_portion_meal", [a["key"] for a in advice])
        self.assertTrue(any("먹은 양은 같은데" in a["text"] for a in advice))

    def test_food_leftovers_from_less_eaten_have_distinct_action(self):
        self.food_periods(eaten=60)
        advice = self.result()["advice"]
        self.assertIn("review_intake_meal", [a["key"] for a in advice])
        self.assertTrue(any("준 양은 같은데" in a["text"] for a in advice))
        self.assertNotIn("review_food_portion_meal", [a["key"] for a in advice])

    def test_opposite_provided_and_consumed_trends_get_confirmation_not_portion_direction(self):
        self.food_periods(quantity=120, eaten=60)
        result = self.result()
        self.assertIn("conflict", next(c for c in result["cards"] if c["key"] == "balance")["changes"])
        self.assertTrue(any(a["kind"] == "conflict" for a in result["advice"]))

    def test_true_zero_consumed_is_used_but_missing_consumed_is_not_zero(self):
        self.food_periods(old_eaten=20, eaten=0)
        card = self.card("balance")
        zero = next(b for b in card["breakdown"] if b["key"] == "meal_consumed_g_observed")
        self.assertEqual(zero["value"], "0")
        self.record("meal", END, quantity=100, consumed=None, unit="g")
        card = self.card("balance")
        zero = next(b for b in card["breakdown"] if b["key"] == "meal_consumed_g_observed")
        # END already has a full record; the missing amount drops that day from the four.
        self.assertEqual(zero["recent_days"], 3)
        self.assertEqual(zero["value"], "0")

    def test_water_refill_and_sleep_alarm_never_become_measurements(self):
        self.record("water", END, kind="refill", amount=500, unit="ml")
        self.record("sleep", END, kind="sleep", minutes=480, _entry_kind="schedule")
        balance = self.card("balance")
        self.assertNotIn("water_measured", [b["key"] for b in balance["breakdown"]])
        self.assertNotIn("rest_time", [b["key"] for b in balance["breakdown"]])
        self.assertFalse(self.card("pattern")["has_data"])

    def test_activity_overlap_and_midnight_are_counted_once(self):
        self.record("walk", END, hour=10, minutes=30)
        self.record("training", END, hour=10, minute=10, minutes=10, skill="기다려")
        self.record("walk", END-timedelta(days=1), hour=23, minute=50, minutes=30)
        card = self.card("balance")
        points = {p["date"]: p["value"] for p in card["series"]}
        self.assertEqual(points[END.isoformat()], 50)
        self.assertEqual(points[(END-timedelta(days=1)).isoformat()], 10)

    def test_activity_composition_only_does_not_claim_total_decline(self):
        for day, walk, play in ((date(2026, 11, 6), 40, 10), (date(2026, 11, 7), 40, 10), (date(2026, 11, 8), 40, 10), (date(2026, 11, 9), 40, 10), (date(2026, 11, 15), 20, 30), (date(2026, 11, 16), 20, 30), (date(2026, 11, 17), 20, 30), (date(2026, 11, 18), 20, 30)):
            self.record("walk", day, hour=8, minutes=walk)
            self.record("play", day, hour=10, minutes=play, kind="공")
        card = self.card("balance")
        self.assertEqual(card["changes"], ["composition"])
        self.assertIn("전체 활동 시간은 같지만", card["summary"])
        self.assertEqual(self.result()["advice"], [])

    def test_food_composition_only_is_detected_without_nutritional_equivalence(self):
        for day, meal, treat in ((date(2026, 11, 6), 90, 10), (date(2026, 11, 7), 90, 10), (date(2026, 11, 8), 90, 10), (date(2026, 11, 9), 90, 10), (date(2026, 11, 15), 80, 20), (date(2026, 11, 16), 80, 20), (date(2026, 11, 17), 80, 20), (date(2026, 11, 18), 80, 20)):
            self.record("meal", day, hour=8, quantity=meal, unit="g")
            self.record("treat", day, hour=10, quantity=treat, unit="g")
        card = self.card("balance")
        self.assertEqual(card["changes"], ["composition"])
        self.assertIn("총량은 같지만", card["summary"])
        self.assertNotIn("영양", card["summary"])

    def test_new_activity_module_makes_total_comparison_partial(self):
        for day in (date(2026, 11, 6), date(2026, 11, 7), date(2026, 11, 16), date(2026, 11, 17)):
            self.record("walk", day, hour=8, minutes=30)
        self.record("play", date(2026, 11, 16), hour=10, minutes=20)
        self.record("play", date(2026, 11, 17), hour=10, minutes=20)
        total = next(f for f in self.card("balance")["findings"] if f["key"] == "activity_total")
        self.assertFalse(total["comparable"])
        self.assertIn("종류", total["reason"])

    def test_single_module_remains_usable_without_inventing_other_modules(self):
        self.room.module_settings.exclude(key="walk").update(enabled=False)
        for day, n in ((date(2026, 11, 6), 30), (date(2026, 11, 7), 30),
                       (date(2026, 11, 16), 20), (date(2026, 11, 17), 20)):
            self.record("walk", day, minutes=n)
        result = self.result()
        self.assertEqual(result["coverage"]["modules"], ["walk"])
        card = next(c for c in result["cards"] if c["key"] == "balance")
        self.assertEqual(card["value"], "20")
        self.assertEqual(card["coverage"]["modules"], ["walk"])
        self.assertNotIn("부족", card["summary"])

    def test_first_meal_time_does_not_create_intervals_from_nine_once_daily_records(self):
        for i in range(9):
            self.record("meal", END-timedelta(days=i), hour=8, quantity=100, unit="g")
        card = self.card("pattern")
        self.assertEqual(card["coverage"]["meal_interval_days"], 0)
        self.assertEqual(next(b for b in card["breakdown"] if b["label"] == "사료 급여 간격")["value"], "보류")
        self.assertTrue(card["series"])

    def test_midnight_circular_time_is_small_shift_not_noon(self):
        for day in OLD_DAYS:
            self.record("meal", day, hour=23, minute=50, quantity=100, unit="g")
        for day in NEW_DAYS:
            self.record("meal", day, hour=0, minute=10, quantity=100, unit="g")
        card = self.card("pattern")
        self.assertEqual(card["value"], "00:10")
        self.assertEqual(card["breakdown"][0]["change"], "+20분")
        self.assertEqual(card["changes"], ["time"])

    def test_backfilled_scheduled_times_are_excluded_but_confirmed_actual_is_used(self):
        scheduled = self.record("meal", END, quantity=100, unit="g", _schedule={"date": END.isoformat()},
                                _provenance={"source": "manual", "time_basis": "scheduled"})
        legacy = self.record("walk", END, hour=9, minutes=20, _schedule={"date": END.isoformat()})
        confirmed = self.record("play", END, hour=10, minutes=20,
                                _provenance={"source": "confirmed", "time_basis": "actual"})
        card = self.card("pattern")
        self.assertNotIn(str(scheduled.pk), card["evidence_ids"])
        self.assertNotIn(str(legacy.pk), card["evidence_ids"])
        self.assertIn(str(confirmed.pk), card["evidence_ids"])

    def test_unknown_observations_are_not_normal_and_duplicate_day_is_not_repetition(self):
        self.record("toilet", END, kind="observed", condition="unknown")
        self.assertEqual(self.card("condition")["value"], "—")
        for hour in (8, 12, 18):
            self.record("toilet", END, hour=hour, kind="stool", condition="different")
        result = self.result()
        card = next(c for c in result["cards"] if c["key"] == "condition")
        self.assertEqual(card["value"], "1")
        self.assertNotIn("repeated", card["changes"])
        self.assertEqual(result["advice"], [])

    def test_condition_increase_decrease_and_conflict_keep_distinct_days(self):
        for day in OLD_DAYS:
            self.record("toilet", day, kind="stool", condition="usual")
        for day in NEW_DAYS:
            self.record("toilet", day, kind="stool", condition="different")
        card = self.card("condition")
        self.assertEqual(card["findings"][0]["change"], "increase")
        self.assertIn("repeated", card["changes"])
        self.record("toilet", date(2026, 11, 17), hour=18, kind="stool", condition="usual")
        result = self.result()
        self.assertIn("conflict", next(c for c in result["cards"] if c["key"] == "condition")["changes"])
        self.assertEqual(sum(a["key"] == "review_observation" for a in result["advice"]), 1)

    def test_change_note_is_care_event_not_body_symptom(self):
        event = self.record("observation", date(2026, 11, 16), category="food_change", condition="different", detail="사료 변경")
        cards = {c["key"]: c for c in self.result()["cards"]}
        self.assertNotIn(str(event.pk), cards["condition"]["evidence_ids"])
        self.assertEqual(cards["care"]["event"]["id"], str(event.pk))

    def test_care_event_compares_equal_actual_periods_and_never_claims_causality(self):
        self.record("observation", date(2026, 11, 16), category="food_change", detail="사료 변경")
        for day in (date(2026, 11, 14), date(2026, 11, 15)):
            self.record("meal", day, quantity=100, consumed=90, unit="g")
        for day in (date(2026, 11, 17), date(2026, 11, 18)):
            self.record("meal", day, quantity=100, consumed=70, unit="g")
        card = self.card("care")
        self.assertEqual(card["event"]["window_days"], 2)
        self.assertIn("decrease", card["changes"])
        self.assertIn("전후", card["summary"]);self.assertNotIn("때문", card["summary"]);self.assertNotIn("효과가", card["summary"])

    def test_planned_and_skipped_medication_are_not_actual_care_events(self):
        self.record("medication", END, status="planned", result="given")
        self.record("medication", END, result="skipped")
        self.assertFalse(self.card("care")["has_data"])

    def test_past_edit_rebuilds_both_current_and_comparison_values(self):
        self.food_periods(old_quantity=100, quantity=120)
        before = next(b for b in self.card("balance")["breakdown"] if b["key"] == "meal_provided_g_observed")
        self.assertEqual(before["change"], "+20")
        for a in Activity.objects.filter(room=self.room, module="meal", occurred_at__date__lt=date(2026, 11, 12)):
            a.payload["quantity"] = 120
            a.save(update_fields=["payload"])
        after = next(b for b in self.card("balance")["breakdown"] if b["key"] == "meal_provided_g_observed")
        self.assertEqual(after["change"], "0")
        self.assertNotIn("review_food_portion_meal", [a["key"] for a in self.result()["advice"]])

    def test_duplicate_supplied_rows_do_not_double_evidence_or_values(self):
        row = self.record("meal", END, quantity=100, unit="g")
        result = self.result(records=[row, row])
        balance = next(c for c in result["cards"] if c["key"] == "balance")
        self.assertEqual(balance["value"], "100")
        self.assertEqual(balance["evidence_ids"], [str(row.pk)])

    def test_legacy_detail_keeps_automatic_settings_out_of_actual_totals_and_charts(self):
        automatic = {"source": "automatic", "time_basis": "scheduled"}
        self.record("meal", END, quantity=300, consumed=300, unit="g", _provenance=automatic,
                    nutrition={"kcal": "1200", "basis": "consumed"})
        stats = get_statistics(self.room, "meal", END, END, member=self.owner)
        self.assertEqual(stats["count"], 0)
        self.assertEqual(stats["automatic_count"], 1)
        self.assertEqual(stats["automatic_summary"][0]["value"], "300")
        self.assertFalse(any(chart["has_data"] for chart in stats["charts"]))
        actual = self.record("meal", END, hour=13, quantity=50, consumed=40, unit="g",
                             nutrition={"kcal": "160", "basis": "consumed"})
        stats = get_statistics(self.room, "meal", END, END, member=self.owner)
        self.assertEqual(stats["count"], 1)
        self.assertEqual((stats["_primary_value"], stats["primary_unit"]), (50, "g"))
        self.assertEqual(stats["automatic_count"], 1)
        self.assertEqual(sum(p.get("_raw_value", 0) for c in stats["charts"] for p in c["points"]), 160)

    def test_legacy_routine_generated_entry_is_not_performed_completion(self):
        day = NOW.date()
        routine = self.routine(("meal",))
        activity = self.record("meal", day, hour=8, quantity=100, unit="g",
                               _provenance={"source": "automatic", "time_basis": "scheduled"})
        RoutineRun.objects.create(item=routine.items.get(), date=day, activity=activity)
        schedule = routine_schedule(self.owner, day)
        self.assertEqual(schedule[0]["done"], 0)
        self.assertTrue(schedule[0]["items"][0]["automatic"])
        self.assertEqual(schedule[0]["items"][0]["status"], "자동 기록 · 확인 전")
        activity.payload["_provenance"] = {"source": "confirmed", "time_basis": "actual"}
        activity.save(update_fields=["payload"])
        self.assertEqual(routine_schedule(self.owner, day)[0]["done"], 1)

    def test_partial_consumption_capture_does_not_produce_portion_advice(self):
        self.food_periods(quantity=120)
        self.record("meal", date(2026, 11, 16), hour=18, quantity=100, unit="g")
        self.assertNotIn("review_food_portion_meal", [a["key"] for a in self.result()["advice"]])

    def test_unlike_piece_foods_have_separate_facts(self):
        for day, a, b in ((date(2026, 11, 7), 1, 100), (date(2026, 11, 17), 2, 50)):
            self.record("treat", day, food_name="큰 간식", quantity=a, unit="piece")
            self.record("treat", day, hour=18, food_name="작은 간식", quantity=b, unit="piece")
        facts = [b for b in self.card("balance")["breakdown"] if "provided_piece" in b["key"]]
        self.assertEqual(len(facts), 2)
        self.assertEqual({f["value"] for f in facts}, {"2", "50"})
        self.assertTrue(all("간식" in f["label"] for f in facts))

    def test_play_sessions_and_minutes_belong_to_activity_only(self):
        for day in OLD_DAYS:
            self.record("play", day, kind="ball", minutes=10, reaction="engaged")
        for day in NEW_DAYS:
            self.record("play", day, kind="ball", minutes=10, reaction="little")
        card = self.card("condition")
        self.assertFalse(card["evidence_ids"])
        activity = self.card("balance")
        self.assertEqual(len(activity["evidence_ids"]), 8)
        for period in activity["activity_totals"].values():
            self.assertEqual((period["play_count"], period["play_minutes"]), (4, 40))
        self.assertEqual(card["coverage"]["observed_days"], 0)
        self.assertFalse(card["series"])
        self.assertNotIn("response", card["changes"])
        self.assertNotIn("review_observation", [a["key"] for a in self.result()["advice"]])

    def test_training_counts_across_skills_without_duration(self):
        for day in (date(2026, 11, 6), date(2026, 11, 7)):
            self.record("training", day, skill="기다려", attempts=10, successes=5)
        self.record("training", date(2026, 11, 16), skill="기다려", attempts=1, successes=1)
        self.record("training", date(2026, 11, 17), skill="기다려", attempts=9, successes=1)
        self.record("training", date(2026, 11, 17), hour=18, skill="새 과제", attempts=10, successes=10)
        self.assertFalse(self.card("condition")["evidence_ids"])
        activity = self.card("balance")
        self.assertEqual(len(activity["evidence_ids"]), 5)
        before, recent = (activity["activity_totals"][k] for k in ("before", "recent"))
        self.assertEqual((before["attempts"], before["successes"]), (20, 10))
        self.assertEqual((recent["attempts"], recent["successes"]), (20, 12))

    def test_missing_duration_preserves_measured_minutes_and_sources(self):
        from care.reporting.daily_grid import recent_days
        for module in ("play", "walk"):
            self.record(module, END, hour=9, minutes=15)
            self.record(module, END, hour=11, minutes=None)
        balance = self.card("balance")
        self.assertEqual(len(balance["evidence_ids"]), 4)
        self.assertEqual(balance["activity_totals"]["recent"]["play_minutes"], 15)
        self.assertEqual(balance["activity_totals"]["recent"]["play_count"], 2)
        self.assertEqual(recent_days(self.owner, END)["rows"]["activity_min"]["values"][END], "15")
        self.assertFalse(next(f for f in balance["findings"] if f["key"] == "activity_total")["comparable"])

    def test_pattern_density_uses_only_completed_events_in_period(self):
        from care.reporting.overview_charts import pattern_view
        for hour in (0, 7, 7, 9, 23):
            self.record("meal", END, hour=hour, minute=59, quantity=20, unit="g")
        self.record("meal", OLD_DAYS[0], hour=7, quantity=10, unit="g")
        self.record("meal", END, hour=10, status="planned")
        rows = pattern_view(self.card("pattern"), END, END)
        from care.reporting.overview_charts import clock_density
        self.assertEqual(rows, [{"label":"사료 급여", **clock_density([59, 479, 479, 599, 1439])}])

    def test_clock_density_three_meals_midnight_and_irregular_activity(self):
        from care.reporting.overview_charts import clock_density
        meals = [457, 739, 1132]
        fixed = clock_density(meals * 7)
        spread = clock_density([m+d for m in meals for d in (-40,-25,-15,0,15,25,40)])
        self.assertEqual(fixed["peaks"], meals)
        self.assertEqual(spread["peaks"], meals)
        self.assertGreater(sum(spread["density"]), sum(fixed["density"]))
        midnight = clock_density([1435, 5, 0])
        self.assertEqual(midnight["peaks"], [0])
        self.assertEqual(midnight["density"][0], midnight["density"][-1])
        self.assertEqual(clock_density([419])["peaks"], [419])
        self.assertEqual(clock_density(list(range(0,1440,30)))["peaks"], [])

    def test_same_minute_repeats_and_zero_success(self):
        from care.reporting.daily_grid import recent_days
        for module in ("meal", "treat", "play", "training", "sleep", "walk"):
            for _ in range(2):
                self.record(module, END, minutes=10, attempts=5, successes=0, unit="g", quantity=12)
        self.record("training", END, minutes=10)
        rows = recent_days(self.owner, END)["rows"]
        for module in ("meal", "treat", "play", "training", "sleep", "walk"):
            self.assertEqual(rows["count_" + module]["values"][END], "3회" if module == "training" else "2회")
        self.assertEqual(len(self.card("pattern")["evidence_ids"]), 13)
        totals = self.card("balance")["activity_totals"]["recent"]
        self.assertEqual((totals["play_count"], totals["play_minutes"]), (2, 10))
        self.assertEqual((totals["attempts"], totals["successes"]), (10, 0))

    def test_environment_locations_units_and_ph_latest_stay_separate(self):
        self.record("environment", date(2026, 11, 6), metric="temperature", location="케이지", value=68, unit="F")
        self.record("environment", date(2026, 11, 16), metric="temperature", location="케이지", value=24, unit="C")
        self.record("environment", date(2026, 11, 16), metric="temperature", location="방", value=18, unit="C")
        for day, n in ((date(2026, 11, 6), 7), (date(2026, 11, 7), 8),
                       (date(2026, 11, 16), 6), (date(2026, 11, 17), 5)):
            self.record("environment", day, metric="ph", location="수조", value=n, unit="ph")
        card = self.card("condition")
        pairs = {p["key"]: p for p in card["chart"]["comparisons"]}
        self.assertEqual((pairs["environment:temperature:케이지"]["before"], pairs["environment:temperature:케이지"]["recent"]), (20, 24))
        self.assertFalse(pairs["environment:temperature:방"]["comparable"])
        self.assertEqual((pairs["environment:ph:수조"]["before"], pairs["environment:ph:수조"]["recent"]), (8, 5))
        self.assertEqual(card["coverage"]["observed_days"], 0)
        self.assertEqual(self.result()["advice"], [])

    def test_condition_decrease_keeps_missing_days_unknown(self):
        for day in OLD_DAYS:
            self.record("observation", day, category="skin", condition="different")
        for day in NEW_DAYS:
            self.record("observation", day, category="skin", condition="usual")
        self.record("observation", END, category="skin", condition="unknown")
        card = self.card("condition")
        self.assertIn("decrease", card["changes"])
        self.assertEqual(card["coverage"]["observed_days"], 4)
        self.assertEqual(card["coverage"]["unknown_records"], 1)
        self.assertEqual(self.result()["advice"], [])

    def test_weight_repeated_increase_and_decrease_keep_actual_measurements(self):
        # Each step is past the 2% weight limit in care.reporting.change.
        for values, expected in (((8, 8.2, 8.4), "increase"), ((8.4, 8.2, 8), "decrease")):
            with self.subTest(expected=expected):
                Activity.objects.filter(room=self.room).delete()
                for offset, n in zip((10, 5, 0), values):
                    self.record("weight", END-timedelta(days=offset), weight=n, unit="kg")
                card = self.card("weight")
                self.assertEqual(card["changes"], [expected])
                self.assertIn("review_weight_measurements", [a["key"] for a in self.result()["advice"]])

    def test_weight_context_activity_union_is_clipped_to_measurements(self):
        self.record("weight", END, hour=9, weight=8, unit="kg")
        self.record("weight", END, hour=10, weight=8.1, unit="kg")
        self.record("walk", END, hour=8, minute=50, minutes=30)
        self.record("training", END, hour=9, minutes=30, skill="기다려")
        self.record("play", END, hour=9, minute=50, minutes=30, reaction="unknown")
        row = next(b for b in self.card("weight")["breakdown"] if "지난 측정 이후 총 활동 시간" in b["label"])
        self.assertEqual(row["value"], "40")

    def test_pattern_variability_can_change_with_same_representative_time(self):
        for day, hour in ((date(2026, 11, 6), 7), (date(2026, 11, 7), 9), (date(2026, 11, 8), 7), (date(2026, 11, 9), 9), (date(2026, 11, 15), 6), (date(2026, 11, 16), 10), (date(2026, 11, 17), 6), (date(2026, 11, 18), 10)):
            self.record("meal", day, hour=hour, quantity=100, unit="g")
        card = self.card("pattern")
        self.assertEqual(card["value"], "08:00")
        self.assertEqual(card["change"], "시각 편차 변화")
        self.assertEqual(card["changes"], ["time"])

    def test_meal_gap_changes_even_when_first_time_stays_the_same(self):
        for day, second in ((date(2026, 11, 6), 12), (date(2026, 11, 7), 12), (date(2026, 11, 8), 12), (date(2026, 11, 9), 12), (date(2026, 11, 15), 18), (date(2026, 11, 16), 18), (date(2026, 11, 17), 18), (date(2026, 11, 18), 18)):
            self.record("meal", day, hour=8, quantity=50, unit="g")
            self.record("meal", day, hour=second, quantity=50, unit="g")
        card = self.card("pattern")
        self.assertEqual(card["value"], "08:00")
        self.assertEqual(card["change"], "사료 급여 간격 변화")
        gap = next(c for c in card["chart"]["comparisons"] if c["key"] == "meal_gaps")
        self.assertEqual((gap["before"], gap["recent"]), (240, 600))

    def test_duplicate_action_text_across_food_modules_merges_its_evidence(self):
        self.food_periods(quantity=120)
        for day, n in ((date(2026, 11, 6), 10), (date(2026, 11, 7), 10), (date(2026, 11, 8), 10), (date(2026, 11, 9), 10), (date(2026, 11, 15), 12), (date(2026, 11, 16), 12), (date(2026, 11, 17), 12), (date(2026, 11, 18), 12)):
            self.record("treat", day, quantity=n, consumed=8, unit="g")
        advice = self.result()["advice"]
        portion = [a for a in advice if a["key"].startswith("review_food_portion_")]
        self.assertEqual(len(portion), 1)
        self.assertEqual({e["module"] for e in portion[0]["evidence"]}, {"meal", "treat"})

    def test_retired_grooming_and_life_observation_preserve_current_module_permissions(self):
        grooming = self.record("grooming", END, task="brush")
        old_note = self.record("reproduction", END, kind="other", detail="이전 생활 메모")
        cards = {c["key"]: c for c in self.result()["cards"]}
        self.assertIn(str(grooming.pk), cards["care"]["evidence_ids"])
        self.assertIn(str(old_note.pk), cards["condition"]["evidence_ids"])
        self.room.module_settings.filter(key="hygiene").update(enabled=False)
        self.assertFalse(self.card("care")["has_data"])

    def test_incomplete_activity_day_cannot_look_like_a_smaller_complete_total(self):
        for day in (date(2026, 11, 6), date(2026, 11, 7)):
            self.record("walk", day, hour=8, minutes=40)
        for day in (date(2026, 11, 16), date(2026, 11, 17)):
            self.record("walk", day, hour=8, minutes=10)
            self.record("walk", day, hour=10, minutes=None)
        card = self.card("balance")
        total = next(f for f in card["findings"] if f["key"] == "activity_total")
        self.assertFalse(total["comparable"])
        self.assertEqual(card["value"], "—")
        self.assertNotIn("감소", card["summary"])
        self.assertEqual(card["coverage"]["missing"], 4)

    def test_multiple_products_at_one_meal_time_do_not_create_zero_meal_gaps(self):
        for hour in (8, 8):
            self.record("meal", END, hour=hour, quantity=50, unit="g")
        card = self.card("pattern")
        self.assertEqual(card["coverage"]["meal_interval_days"], 0)
        self.record("meal", END, hour=18, quantity=50, unit="g")
        card = self.card("pattern")
        gap = next(c for c in card["chart"]["comparisons"] if c["key"] == "meal_gaps")
        self.assertEqual(gap["recent"], 600)
