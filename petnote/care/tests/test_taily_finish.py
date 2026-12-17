"""Focused checks for overview disclosure and recoverable cadence failures."""
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from django.db import OperationalError
from django.urls import reverse

from care import services
from care.models import CareCadence
from care.presentation.overview import integrated_context
from care.reporting.status_view import context_for

from .test_taily import UI, TailyCase


class OverviewDisclosureTests(TailyCase):
    def populate(self):
        for key in ("meal", "weight", "walk", "hygiene", "medication", "veterinary", "inventory"):
            response = self.quick(key)
            self.assertEqual(response.status_code, 200, response.content)
        self.quick("observation", condition="different", detail="관찰한 변화")

    def test_plain_summary_exposes_results_not_methods(self):
        self.populate()
        context = context_for(self.owner)
        response = self.client.get(reverse("overview", args=[self.room.pk]))
        self.assertContains(response, "<h1>최근 통계</h1>", html=True)
        self.assertContains(response, "오늘 평소와 다르다고")
        self.assertNotContains(response, "data-summary-primary")
        # The median row appears only when this period has a measurement; never "측정 기록 없음".
        self.assertNotContains(response, "측정 기록 없음")
        for term in ("MAD", "기울기", "계산 방법과 한계"):
            self.assertNotContains(response, term)
        # Legacy analysis links remain accessible alongside the five integrated views.
        for item in context["status_cards"]:
            self.assertEqual(self.client.get(item["url"]).status_code, 200)
        cards = response.context["report"]["integrated"]["cards"]
        self.assertEqual([card["key"] for card in cards], ["weight", "balance", "pattern", "condition", "care"])
        for title in ("체중 변화", "급여·활동", "생활 패턴", "몸 상태", "병원·관리 이력"):
            self.assertContains(response, title)
        self.assertContains(response, "항목별 상세")
        self.assertContains(response, "항목별 상세 근거")
        self.assertContains(response, 'aria-labelledby="today-observations-title"')
        self.assertNotContains(response, '오늘 기록은 위 비교에 들어가지 않아요.')
        self.assertContains(response, '<details class="integrated-evidence-section" id="integrated-evidence">')
        for key in response.context["report"]["enabled"]:
            self.assertContains(response, f'<details class="integrated-module" data-module-detail="{key}">')
        for card in response.context["report"]["module_cards"]:
            self.assertContains(response, card["name"])
            for metric in card["metrics"]:
                self.assertContains(response, metric["before"]["text"])
                self.assertContains(response, metric["recent"]["text"])
        self.assertEqual(self.client.get(reverse("analysis_method", args=[self.room.pk])).status_code, 302)

    def test_guest_summary_and_distribution_do_not_reveal_sensitive_records(self):
        self.populate()
        owner = integrated_context(self.owner)
        guest = integrated_context(self.guest)
        forbidden = {"medication", "veterinary", "expense"}
        self.assertFalse(forbidden & {x["module"] for x in guest["stories"]})
        self.assertFalse(forbidden & {x["key"] for x in guest["cards"]})
        self.assertLess(guest["record_count"], owner["record_count"])
        self.assertEqual(sum(x["total"] for x in guest["distribution"]), guest["record_count"])
        response = self.client_for(self.guest).get(reverse("overview", args=[self.room.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, '투약 확인')
        self.assertNotContains(response, '병원·예방접종 확인')

    def test_empty_summary_has_no_fabricated_values(self):
        context = integrated_context(self.owner)
        self.assertEqual(context["summary_primary"], [])
        self.assertEqual(context["summary_additional"], [])
        self.assertEqual(context["record_count"], 0)
        response = self.client.get(reverse("overview", args=[self.room.pk]))
        self.assertContains(response, '아직 비교할 기록이 없어요')
        cards = response.context["report"]["integrated"]["cards"]
        self.assertEqual(len(cards), 5)
        for card in cards:
            self.assertFalse(card["has_data"])
            self.assertEqual(card["value"], "—")
            self.assertEqual(card["series"], [])
        self.assertNotContains(response, 'class="summary-more"')

    def test_summary_detail_links_keep_same_room_and_period(self):
        self.populate()
        context = integrated_context(self.owner)
        for story in context["stories"]:
            url = urlparse(story["url"])
            self.assertIn(str(self.room.pk), url.path)
            query = parse_qs(url.query)
            self.assertEqual(query["start"], [context["start"].isoformat()])
            self.assertEqual(query["end"], [context["today"].isoformat()])
            self.assertEqual(self.client.get(story["url"]).status_code, 200)


class CadenceFailureRecoveryTests(TailyCase):
    def test_busy_save_preserves_form_and_retry_creates_one_cadence(self):
        data = {"activity": "hygiene:task:teeth", "title": "재시도 양치", "interval": 2,
                "unit": "days", "first_due": services.local_date(self.room).isoformat(), "active": "on"}
        url = reverse("cadence_new", args=[self.room.pk])
        with patch("care.views.interactions.cadences.save", side_effect=OperationalError("busy")):
            response = self.client.post(url, data)
        self.assertEqual(response.status_code, 503)
        self.assertContains(response, '재시도 양치', status_code=503)
        self.assertContains(response, '다시 저장해 주세요', status_code=503)
        self.assertEqual(CareCadence.objects.filter(room=self.room).count(), 0)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(CareCadence.objects.filter(room=self.room).count(), 1)

    def test_busy_snooze_does_not_change_schedule(self):
        cadence = self.cadence()
        old_version = cadence.version
        data = {"version": cadence.version, "until": (services.local_date(self.room)+timedelta(days=2)).isoformat()}
        url = reverse("cadence_snooze", args=[self.room.pk, cadence.pk])
        with patch("care.views.interactions.cadences.snooze", side_effect=OperationalError("busy")):
            response = self.client.post(url, data, **UI)
        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.json()["ok"])
        cadence.refresh_from_db()
        self.assertEqual(cadence.version, old_version)
        self.assertIsNone(cadence.snoozed_until)
        self.assertEqual(self.client.post(url, data, **UI).status_code, 200)
        cadence.refresh_from_db()
        self.assertEqual(cadence.snoozed_until.isoformat(), data["until"])
