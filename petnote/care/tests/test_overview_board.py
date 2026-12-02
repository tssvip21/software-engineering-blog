from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from django.urls import reverse

from care.models import Activity
from care.reporting.module_reports import build_report
from care.templatetags.overview_charts import overview_focus

from .test_functional import CareCase


class OverviewBoardTests(CareCase):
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
        self.assertEqual(view["balance"]["groups"][0]["title"], "제공량")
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

    def test_default_page_and_period_switch_render_all_five_views(self):
        self.client.force_login(self.owner_user)
        for days in (7, 30, 90):
            response = self.client.get(reverse("overview", args=[self.room.pk]), {"days": days, "end": self.end})
            self.assertContains(response, 'data-focus="', count=5)
            self.assertContains(response, 'class="ask focus-advice"')
            self.assertContains(response, '<details class="integrated-modules overview-module-disclosure"')
            self.assertContains(response, f'class="on" aria-current="page">{days}일</a>', count=1)
