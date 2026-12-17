from datetime import date, datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.urls import reverse

from care.models import Activity
from care.reporting.module_reports import build_report
from care.templatetags.overview_charts import overview_focus

from .test_functional import CareCase
from care.tests.periods_helpers import RollingPeriods


class OverviewBoardTests(RollingPeriods, CareCase):
    end = date(2026, 11, 18)

    def add_record(self, module, days_ago, **payload):
        date_ = self.end - timedelta(days=days_ago)
        at = datetime.combine(date_, datetime.min.time(), ZoneInfo("Asia/Seoul")).replace(hour=8)
        return Activity.objects.create(room=self.room, author=self.owner, module=module, occurred_at=at,
                                       status="done", payload=payload)

    def test_observed_conflicting_and_missing_dates_remain_distinct(self):
        self.add_record("observation", 1, category="appetite", condition="usual")
        self.add_record("observation", 1, category="appetite", condition="different")
        self.add_record("observation", 0, category="appetite", condition="unknown")
        self.add_record("meal", 0, quantity=80, unit="g")
        report = build_report(self.owner, 7, end=self.end)
        view = overview_focus(report)
        row = view["condition"]["rows"][0]
        self.assertEqual([c["state"] for c in row["cells"]], ["unknown"] * 5 + ["conflict", "unknown"])
        self.assertEqual(view["cards"]["condition"]["value"], "1")
        self.assertEqual(view["balance"]["groups"][0]["title"], "급여량")
        self.assertFalse(view["weight"]["graph"]["tracks"])

    def test_zero_baseline_keeps_minutes_and_scoped_observations(self):
        self.add_record("walk", 0, minutes=12)
        self.add_record("weight", 0, weight="8.2", unit="kg")
        self.add_record("weight", 20, weight="5", unit="kg")
        view = overview_focus(build_report(self.owner, 7, end=self.end))
        self.assertEqual(view["balance"]["unit"], "분")
        self.assertEqual(len(view["weight"]["graph"]["dots"]), 1)
        self.assertIn(("내 기록 중앙값", "8.2 kg · 1일 측정"), view["weight"]["rows"])
        self.assertEqual(view["care"]["date_count"], 0)

    def test_condition_tiles_count_visits_per_recorded_day(self):
        from care.presentation.plain_overview import condition_text

        self.add_record("toilet", 1, kind="stool", condition="usual")
        self.add_record("toilet", 1, kind="stool", condition="usual")
        self.add_record("toilet", 1, kind="urine", condition="usual")
        self.add_record("toilet", 0, kind="urine", condition="usual")
        self.add_record("water", 0, kind="measured", amount="200", unit="ml")
        self.add_record("observation", 0, category="appetite", condition="usual", detail="아침을 조금 남겼어요")
        card = next(c for c in build_report(self.owner, 7, end=self.end)["integrated"]["cards"] if c["key"] == "condition")
        signals = {s["key"]: s for s in card["signals"]}
        # Two stools over two recorded toilet days; a day with only urine counts as zero stools.
        self.assertEqual(signals["signal:toilet:stool"]["recent"], 1.0)
        self.assertEqual(signals["signal:toilet:urine"]["recent"], 1.0)
        self.assertEqual(signals["water_measured"]["recent"], 200.0)
        self.assertEqual(card["latest_note"]["text"], "아침을 조금 남겼어요")
        text = condition_text(card, "지난 주")
        self.assertEqual([t["label"] for t in text["tiles"]], ["하루 대변", "하루 소변", "하루 마신 물", "상태 메모"])
        self.assertEqual((text["big"], text["unit"], text["caption"]), ("1", "회", "하루 대변"))
        self.assertTrue(all(t["note"].startswith("기록한") for t in text["tiles"][:3]))

    def test_default_page_and_period_switch_render_all_five_views(self):
        self.client.force_login(self.owner_user)
        for days in (7, 30, 90):
            response = self.client.get(reverse("overview", args=[self.room.pk]), {"days": days, "end": self.end})
            self.assertContains(response, 'data-focus="', count=5)
            # No records: the generic "nothing to compare" box is not shown.
            self.assertNotContains(response, 'class="ask focus-advice"')
            self.assertContains(response, '<details class="integrated-modules overview-module-disclosure"')
            self.assertContains(response, f'class="on" aria-current="page">최근 {days}일</a>', count=1)

    def test_single_measurement_explains_why_a_change_cannot_be_compared(self):
        url = reverse("overview", args=[self.room.pk])
        period = {"days": 7, "end": self.end}
        self.assertContains(self.client.get(url, period), "아직 비교할 기록이 없어요.")
        self.add_record("weight", 1, weight="8.0", unit="kg")
        response = self.client.get(url, period)
        self.assertNotContains(response, "기록은 있지만 아직 변화를 비교하기 어려워요.")
        self.assertContains(response, "아직 한 번만 쟀어요")

    def test_measured_change_links_to_its_card_and_stable_measurements_are_identified(self):
        self.add_record("weight", 7, weight="8.0", unit="kg")
        recent = self.add_record("weight", 1, weight="8.2", unit="kg")
        url = reverse("overview", args=[self.room.pk])
        period = {"days": 7, "end": self.end}
        response = self.client.get(url, period)
        self.assertContains(response, 'href="#analysis-weight" data-analysis-open="weight"')
        self.assertContains(response, "0.2 kg")
        evidence = response.content.decode().split('id="integrated-evidence"', 1)[1].split('id="module-details"', 1)[0]
        self.assertIn("지난 측정보다 200g 늘었어요", evidence)
        for jargon in ("두 측정 사이", "겹침을 뺀", "확인 섭취", "실측 체중", "단위·기준"):
            self.assertNotIn(jargon, evidence)
        recent.payload["weight"] = "8.0"
        recent.save(update_fields=["payload"])
        response = self.client.get(url, period)
        self.assertContains(response, "지난 측정과 같아요.")
        self.assertContains(response, 'href="#analysis-weight" data-analysis-open="weight"')

    def test_overview_page_skips_unused_schedule_and_full_report_keeps_it(self):
        with patch("care.reporting.module_reports.completion_summary", autospec=True) as summary:
            response = self.client.get(reverse("overview", args=[self.room.pk]), {"end": self.end})
            self.assertEqual(response.status_code, 200)
            summary.assert_not_called()
        self.assertIn("schedule", build_report(self.owner, 7, end=self.end))

    def test_prior_only_and_automatic_only_do_not_look_like_unchanged_observations(self):
        def fallback():
            return overview_focus(build_report(self.owner, 7, end=self.end))["fallback"]["text"]

        self.add_record("meal", 9, quantity="50", unit="g",
                        _provenance={"source": "automatic", "time_basis": "scheduled"})
        self.assertIn("자동 기록만 있어요.", fallback())
        self.add_record("weight", 8, weight="8", unit="kg")
        self.assertIn("아직 변화를 비교하기 어려워요.", fallback())
