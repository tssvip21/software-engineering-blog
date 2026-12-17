from datetime import timedelta
from unittest.mock import patch

from django.urls import reverse
from django.utils import timezone

from care.models import Activity
from care.tests.test_functional import CareCase


class VetReportTests(CareCase):
    def setUp(self):
        super().setUp()
        self.url = reverse('vet_report', args=[self.room.pk])
        day = timezone.localdate().isoformat()
        self.period = {'preview': '1', 'start': day, 'end': day, 'modules': ['weight']}

    def preview(self, **changes):
        return self.client.get(self.url, self.period | changes)

    def test_preview_keeps_the_current_membership_for_access_checks(self):
        self.client.force_login(self.member_user)
        result = self.preview()
        state = reverse('room_state', args=[self.room.pk])
        self.assertContains(result, f'data-room-state="{state}"')
        self.assertContains(result, f'data-navigation-context="{self.member.navigation_context}"')
        self.assertContains(result, 'care/shell/app.js')
        self.assertContains(result, 'data-report-status')
        self.assertContains(result, 'data-report-print')
        self.assertEqual(self.client.get(state).headers['X-Petnote-Access'], self.member.navigation_context)
        self.member.active = False
        self.member.save(update_fields=['active'])
        self.assertEqual(self.client.get(state).status_code, 404)
        self.assertEqual(self.preview().status_code, 404)

    def test_weight_change_uses_only_selected_real_measurements(self):
        self.make('weight', weight='8500', unit='g')
        self.make('weight', weight='8.7')
        automatic = self.make('weight', weight='9.5')
        automatic.payload['_provenance'] = {'source': 'automatic', 'time_basis': 'scheduled'}
        automatic.save()
        old = self.make('weight', weight='20')
        Activity.objects.filter(pk=old.pk).update(occurred_at=timezone.now()-timedelta(days=2))
        removed = self.make('weight', weight='3')
        Activity.objects.filter(pk=removed.pk).update(voided=True)
        result = self.preview()
        self.assertContains(result, '+0.2 kg')
        self.assertEqual(len(result.context['rows']), 3)
        self.assertContains(result, '자동 기록 · 확인 전')
        self.assertEqual(result.headers['Cache-Control'], 'no-store, private')

    def test_selected_details_zero_missing_medication_and_notes(self):
        self.make('meal', consumed='0', note='별도 확인한 자유 메모')
        self.make('meal', consumed='')
        self.make('medication', result='skipped')
        result = self.preview(modules=['meal', 'medication'])
        self.assertContains(result, '투약하지 못함')
        self.assertContains(result, '0 g')
        self.assertContains(result, '미기록')
        self.assertNotContains(result, '별도 확인한 자유 메모')
        self.assertContains(self.preview(modules=['meal'], notes='on'), '별도 확인한 자유 메모')
        self.assertNotContains(result, self.owner_user.username + '@')

    def test_live_access_and_no_cross_room_information(self):
        self.client.force_login(self.member_user)
        self.assertEqual(self.preview(modules=['medication']).status_code, 400)
        self.assertEqual(self.preview().status_code, 200)
        self.member.active = False
        self.member.save()
        self.assertEqual(self.preview().status_code, 404)
        self.client.force_login(self.outsider_user)
        self.assertEqual(self.preview().status_code, 404)
        self.client.logout()
        self.assertEqual(self.preview().status_code, 404)

    def test_invalid_period_size_empty_and_edit(self):
        self.assertContains(self.preview(), '해당하는 기록이 없습니다')
        self.assertEqual(self.preview(end='0001-01-01').status_code, 400)
        self.assertEqual(self.preview(start='과거').status_code, 400)
        self.assertEqual(self.preview(modules=[]).status_code, 400)
        self.make('weight')
        with patch('care.views.vet_report.MAX_RECORDS', 0):
            result = self.preview()
            self.assertContains(result, '기간이나 활동을 줄여', status_code=400)
        self.assertContains(self.preview(edit='1'), '보고서 미리보기')

    def test_period_overlap_and_incomplete_distance(self):
        today = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
        self.make('sleep', occurred_at=(today - timedelta(minutes=30)).isoformat(),
                  ended_at=(today + timedelta(minutes=60)).isoformat(), minutes='90')
        walk = self.make('walk', distance='2', distance_unit='km')
        walk.payload['_gps'] = {'complete': False}
        walk.save()
        result = self.preview(modules=['walk', 'sleep'])
        self.assertContains(result, '선택 기간 안의 시간')
        self.assertContains(result, '1시간')
        self.assertContains(result, '일부 구간 거리 · 전체 거리 미확인')
        self.assertContains(result, '+0900')
