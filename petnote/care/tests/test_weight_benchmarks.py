"""Personal measurements, published ranges and study results use separate denominators."""
import json
from datetime import datetime, time, timedelta
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.urls import reverse

from care import services
from care.models import Activity
from care.reporting.integrated import build_integrated
from care.reporting.module_reports import build_report
from .test_functional import CareCase
from care.tests.periods_helpers import RollingPeriods


class WeightBenchmarkTests(RollingPeriods, CareCase):
    def setUp(self):
        super().setUp()
        self.today = services.local_date(self.room)
        self.end = self.today - timedelta(days=1)
        self.start = self.end - timedelta(days=6)

    def record(self, day, *, hour=12, status='done', room=None, voided=False, **payload):
        room = room or self.room
        at = datetime.combine(day, time(hour), ZoneInfo(room.timezone))
        author = self.owner if room == self.room else self.other_room.members.first()
        return Activity.objects.create(room=room, author=author, module='weight', payload=payload,
                                       occurred_at=at, status=status, voided=voided)

    def card(self):
        response = self.client.get(reverse('overview', args=[self.room.pk]), {'end': self.end, 'format': 'json'})
        self.assertEqual(response.status_code, 200)
        cards = response.json()['integrated']['cards']
        self.assertEqual(len(cards), 5)
        return cards[0]

    def test_median_uses_only_last_valid_manual_weight_of_each_local_day(self):
        self.record(self.start, hour=0, weight='100', unit='kg')
        first = self.record(self.start, hour=23, weight='6000', unit='g')
        second = self.record(self.end, hour=9, weight='10', unit='kg')
        self.record(self.end, hour=10, weight='12', unit='kg', status='planned')
        self.record(self.end, hour=11, weight='13', unit='kg', voided=True)
        self.record(self.end, hour=12, weight='99', unit='kg', _provenance={'source': 'automatic'})
        self.record(self.end, hour=13, weight='1000', unit='unknown')
        self.record(self.start - timedelta(days=1), weight='50', unit='kg')
        self.record(self.today, hour=1, weight='200', unit='kg')
        self.record(self.end, room=self.other_room, weight='300', unit='kg')
        scored = self.record(self.end, hour=14, weight='bad', unit='kg', bcs='4.0')
        card = self.card()
        facts = card['weight_benchmarks']
        self.assertEqual(facts['period'], {
            'start': self.start.isoformat(), 'end': self.end.isoformat(), 'measurement_days': 2,
            'median_kg': 8.0, 'median_text': '8', 'evidence_ids': [str(first.pk), str(second.pk)],
        })
        self.assertEqual(card['value'], '10')
        self.assertEqual(facts['bcs']['record_id'], str(scored.pk))
        self.assertEqual(facts['bcs']['assessor'], '평가자 없음')
        self.assertEqual(facts['bcs']['date'], self.end.isoformat())
        self.assertEqual(card['breakdown'][0]['value'], '4')
        html = self.client.get(reverse('overview', args=[self.room.pk]), {'end': self.end})
        self.assertEqual(html.context['report']['weight_benchmarks'], facts)
        self.assertContains(html, '체중 중앙값</dt><dd><b>8kg</b><small>2일 측정</small>')
        self.assertContains(html, '40kg 줄었어요')
        self.assertContains(html, 'class="weight-period-median"')
        full = self.client.get(reverse('statistics', args=[self.room.pk, 'weight']), {'start': self.start, 'end': self.end})
        self.assertEqual(full.context['report']['weight_benchmarks'], facts)
        self.assertContains(full, '측정한 날 2일')

    def test_overview_draws_latest_measurement_against_an_available_breed_range(self):
        self.record(self.end, weight="4", unit="kg")
        reference = {"available": True, "value": Decimal("4"), "low": Decimal("3"),
                     "high": Decimal("6"), "message": "품종의 성체 범위예요."}
        with patch("care.reporting.module_reports.reference_for", return_value=reference):
            response = self.client.get(reverse("overview", args=[self.room.pk]), {"end": self.end})
        self.assertContains(response, 'aria-label="품종 참고 범위와 최근 체중 4 kg의 위치"')
        marker = response.context["report"]["weight_reference"]["value_x"]
        self.assertContains(response, f'<path d="M {marker} 7 V 34"')

    def test_graph_first_measurement_is_the_value_plotted_on_its_first_date(self):
        first_day = self.start - timedelta(days=1)
        self.record(first_day, hour=8, weight=12, unit='kg')
        self.record(first_day, hour=16, weight=5, unit='kg')
        self.record(self.start, weight=8, unit='kg')
        self.record(self.end, weight=9, unit='kg')
        url = reverse('overview', args=[self.room.pk])
        for layout in ('desktop', 'mobile'):
            page = self.client.get(url, {'layout': layout, 'end': self.end})
            self.assertContains(page, f'{first_day.month}월 {first_day.day}일보다 4kg 늘었어요')
            self.assertContains(page, 'class="weight-period-median"')
        self.assertEqual(self.card()['change'], '+1 kg')

    def test_custom_period_can_include_today_and_only_its_measurement_days(self):
        self.record(self.start, weight='1', unit='kg')
        self.record(self.end, weight='4', unit='kg')
        today_score = self.record(self.today, hour=7, bcs=5, bcs_by='guardian')
        today_weight = self.record(self.today, hour=8, weight='5000', unit='g')
        url = reverse('statistics', args=[self.room.pk, 'weight'])
        response = self.client.get(url, {'start': self.today, 'end': self.today})
        facts = response.context['custom_weight']['weight_benchmarks']
        self.assertEqual(facts['period']['evidence_ids'], [str(today_weight.pk)])
        self.assertEqual(facts['period']['median_kg'], 5.0)
        self.assertEqual(facts['bcs']['record_id'], str(today_score.pk))
        self.assertContains(response, '하루만 측정해')
        self.assertContains(response, '보호자 관찰')
        self.assertEqual(response.context['custom_weight']['previous_weight']['text'], '4')

    def test_bcs_only_period_allows_independent_range_and_study_even_without_a_measured_weight(self):
        score = self.record(self.end, bcs=6, bcs_by='vet')
        observation = {'statistic_label': '평균', 'value_kg': Decimal('4.2'), 'n': 21, 'population': '연구 참여 개체',
                       'source': '표본 연구', 'url': 'https://example.org/study', 'observed_period': '2018–2020',
                       'caveat': '연구 참여 개체의 값이에요.'}
        ref = {'available': True, 'breed': {'ko': '검증 품종'}, 'kind': '품종 표준', 'region_label': '해외 자료',
               'low': Decimal('3'), 'high': Decimal('6'), 'observation': observation, 'source': '검증 기관',
               'url': 'https://example.org/standard', 'message': '품종의 성체 범위예요.'}
        with patch('care.reporting.module_reports.reference_for', return_value=ref):
            report = build_report(self.owner, end=self.end)
            card = self.card()
            response = self.client.get(reverse('overview', args=[self.room.pk]), {'end': self.end})
        facts = report['weight_benchmarks']
        self.assertEqual(card['weight_benchmarks'], facts)
        self.assertEqual(card['evidence_ids'], [str(score.pk)])
        self.assertEqual(card['value'], '—')
        self.assertEqual(facts['period']['measurement_days'], 0)
        self.assertIsNone(facts['period']['median_kg'])
        self.assertEqual(facts['bcs']['score'], 6)
        self.assertNotIn('assessed_range', facts['bcs'])
        self.assertEqual(facts['external']['observation']['value_kg'], 4.2)
        self.assertContains(response, '3–6 kg')
        self.assertContains(response, '조사 개체의 평균 4.2 kg')
        self.assertContains(response, '21마리')
        self.assertNotContains(response, 'M  7 V 34')

    def test_assessed_reference_uses_only_the_weight_and_confirmation_from_its_record(self):
        self.record(self.start, weight=10, unit='kg', bcs=7, bcs_by='vet', bcs_adult='yes')
        newer = self.record(self.end, weight=20000, unit='g', bcs=6, bcs_by='vet', bcs_adult='yes')
        assessed = {'low': Decimal('16.7'), 'high': Decimal('18.2'), 'source': 'AAHA', 'url': 'https://example.org/source'}
        with patch('care.breeds.assessed_weight_reference', return_value=assessed) as calculate:
            report = build_report(self.owner, end=self.end)
        calculate.assert_called_once_with(self.owner.room, Decimal('20'), 6, 'vet', self.end,
                                          today=self.today, adult_at_visit='yes')
        self.assertEqual(report['bcs_card']['assessed_range']['weight_text'], '20')
        self.assertEqual(report['bcs_card']['record_id'], str(newer.pk))
        self.record(self.end, hour=13, bcs=6, bcs_by='vet', bcs_adult='yes')
        with patch('care.breeds.assessed_weight_reference') as calculate:
            facts = self.card()['weight_benchmarks']
        calculate.assert_not_called()
        self.assertNotIn('assessed_range', facts['bcs'])

    def test_korean_cat_range_and_study_render_without_becoming_a_personal_statistic(self):
        self.room.species, self.room.breed_key, self.room.maturity = 'cat', 'cat-korean-shorthair', 'adult'
        self.room.save(update_fields=['species', 'breed_key', 'maturity'])
        card = self.card()
        facts = card['weight_benchmarks']
        self.assertEqual(facts['external']['region_label'], '국내 자료')
        self.assertEqual(facts['external']['observation']['region_label'], '국내 연구')
        self.assertEqual(facts['external']['observation']['n'], 15)
        self.assertEqual(facts['external']['observation']['value_kg'], 5.27)
        self.assertEqual((card['has_data'], facts['period']['median_kg']), (False, None))
        response = self.client.get(reverse('module', args=[self.room.pk, 'weight']))
        self.assertContains(response, '3.5–5 kg')
        self.assertContains(response, '조사 개체의 평균 5.27 kg')
        self.assertContains(response, '15마리')
        self.assertContains(response, '표본이 작아요')
        self.room.maturity = 'growing'
        self.room.save(update_fields=['maturity'])
        external = self.card()['weight_benchmarks']['external']
        self.assertFalse(external['available'])
        self.assertIsNone(external['observation'])

    def test_registered_frame_and_origin_without_inventing_a_peer_weight(self):
        self.room.breed_key, self.room.maturity = 'mixed', 'adult'
        self.room.size, self.room.size_origin = 'large', 'manual'
        self.room.save(update_fields=['breed_key', 'maturity', 'size', 'size_origin'])
        self.record(self.end, weight=14, unit='kg')
        external = self.card()['weight_benchmarks']['external']
        self.assertEqual((external['frame_label'], external['frame_origin_label']), ('대형', '직접 선택'))
        self.assertFalse(external['available'])
        self.assertIsNone(external['observation'])
        response = self.client.get(reverse('module', args=[self.room.pk, 'weight']))
        self.assertContains(response, '등록한 체격 <strong>대형</strong> · 직접 선택')
        self.assertNotContains(response, '조사 개체의 평균')
        self.room.size, self.room.size_origin = 'small', 'auto'
        self.room.save(update_fields=['size', 'size_origin'])
        self.assertEqual(self.card()['weight_benchmarks']['external']['frame_origin_label'], '품종 자료에서 제안')
        self.room.size = ''
        self.room.save(update_fields=['size'])
        response = self.client.get(reverse('module', args=[self.room.pk, 'weight']))
        self.assertNotContains(response, '등록한 체격 <strong>')

    def test_frame_guide_is_not_a_breed_range_or_study_and_has_no_weight_position(self):
        self.room.species, self.room.breed_key, self.room.maturity = 'cat', 'mixed', 'adult'
        self.room.size, self.room.size_origin = 'medium', 'manual'
        self.room.save(update_fields=['species', 'breed_key', 'maturity', 'size', 'size_origin'])
        self.record(self.end, weight=4, unit='kg')
        facts = self.card()['weight_benchmarks']
        external = facts['external']
        self.assertFalse(external['available'])
        self.assertIsNone(external['observation'])
        guide = external['frame_guide']
        self.assertGreater(guide['high_kg'], guide['low_kg'])
        self.assertTrue(guide['url'].startswith('https://'))
        self.assertEqual(facts['period']['median_kg'], 4.0)
        response = self.client.get(reverse('module', args=[self.room.pk, 'weight']))
        self.assertContains(response, '국내 체격 안내')
        self.assertContains(response, '평균이나 중앙값은 나와 있지 않아요')
        self.assertNotContains(response, '품종 참고 범위와 최근 실측')

    def test_sparse_period_loads_bounded_historical_weight_and_standalone_score(self):
        for days_ago in range(30, 120):
            self.record(self.end - timedelta(days=days_ago), weight=days_ago, unit='kg')
        score = self.record(self.end - timedelta(days=150), bcs=4, bcs_by='vet')
        with patch.object(Activity, 'from_db', wraps=Activity.from_db) as loaded:
            report = build_report(self.owner, end=self.end, module='weight', card_only=True)
        self.assertLessEqual(loaded.call_count, 4)
        self.assertEqual(report['latest_weight']['text'], '30')
        self.assertEqual(report['bcs_card']['record_id'], str(score.pk))
        self.assertEqual(report['weight_benchmarks']['period']['measurement_days'], 0)

    def test_disabled_observation_is_excluded_from_measurement_interval_notes(self):
        self.record(self.start, weight=4, unit='kg')
        self.record(self.end, weight=5, unit='kg')
        Activity.objects.create(room=self.room, author=self.owner, module='observation', status='done',
                                occurred_at=datetime.combine(self.end, time(7), ZoneInfo(self.room.timezone)),
                                payload={'detail': 'disabled observation'})
        self.room.module_settings.filter(key='observation').update(enabled=False)
        report = build_report(self.owner, end=self.end, module='weight', card_only=True)
        self.assertFalse(report['weight_interval']['notes'])

    def test_disabled_weight_module_does_not_expose_benchmarks_or_import_untrusted_report(self):
        self.record(self.end, weight='8', unit='kg')
        self.room.module_settings.filter(key='weight').update(enabled=False)
        self.assertNotIn('weight_benchmarks', self.card())
        supplied = {'start': self.start, 'end': self.end, 'days': 7, 'enabled': {'weight'},
                    'weight_benchmarks': {'private': 'untrusted'}}
        replay = build_integrated(self.guest, supplied)
        self.assertNotIn('untrusted', json.dumps(replay))
        self.assertFalse(replay['cards'][0]['evidence_ids'])
