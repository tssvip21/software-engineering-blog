"""Actual everyday entry routes preserve all 18 modules' evidence and revisions."""
from datetime import timedelta
from decimal import Decimal
import uuid

from django.urls import reverse
from django.utils import timezone

from care import services
from care.demo_fixtures import record_data
from care.forms import RecordForm
from care.models import Activity
from care.modules import MODULES, SELECTABLE_MODULES
from .test_functional import CareCase


class CompleteModuleRecordsTests(CareCase):
    def entry(self, module, data):
        return self.client.post(reverse('record_entry', args=[self.room.pk, module]), data,
                                HTTP_X_TAILY_DIALOG='1')

    def test_observation_usual_different_unknown_are_distinct_and_saved(self):
        for condition in ('usual', 'different', 'unknown'):
            response = self.entry('observation', record_data('observation', category='appetite',
                condition=condition, detail='관찰하지 못함' if condition=='unknown' else ''))
            self.assertEqual(response.status_code, 200, response.content)
            record = Activity.objects.get(pk=response.json()['id'])
            self.assertEqual(record.payload['condition'], condition)
            self.assertEqual(record.payload['category'], 'appetite')
        self.assertEqual(Activity.objects.filter(module='observation').count(), 3)

    def test_food_and_environment_events_use_existing_observation_field(self):
        for category in ('food_change', 'environment_change'):
            response = self.entry('observation', record_data('observation', category=category,
                condition='unknown', detail='직접 바꾼 내용을 기록'))
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(Activity.objects.get(pk=response.json()['id']).payload['category'], category)

    def test_optional_medication_dose_survives_everyday_save_and_edit(self):
        response = self.entry('medication', record_data('medication', routine_title='저녁 약',
            medicine='처방된 약', dose='0.5', unit='tablet', instruction='사용자가 확인한 처방'))
        self.assertEqual(response.status_code, 200, response.content)
        record = Activity.objects.get(pk=response.json()['id'])
        self.assertEqual(Decimal(record.payload['dose']), Decimal('0.5'))
        data = record_data('medication', client_key=str(record.client_key), version=record.version,
            routine_title='저녁 약', medicine='처방된 약', dose='0.25', unit='tablet', instruction='수정한 처방 기록')
        result = self.client.post(reverse('record_edit', args=[self.room.pk, record.pk]), data)
        self.assertEqual(result.status_code, 302, result.content)
        record.refresh_from_db()
        self.assertEqual(Decimal(record.payload['dose']), Decimal('0.25'))
        self.assertEqual(record.payload['instruction'], '수정한 처방 기록')

    def test_observed_zero_intake_is_not_missing_and_supply_is_not_intake(self):
        for consumed in ('0', ''):
            response = self.entry('meal', record_data('meal', consumed=consumed))
            self.assertEqual(response.status_code, 200, response.content)
            record = Activity.objects.get(pk=response.json()['id'])
            self.assertEqual(record.payload['consumed'], '0' if consumed else None)
            self.assertEqual(record.payload['_provenance'], {'source':'manual','time_basis':'actual'})
        response = self.entry('water', record_data('water', kind='refill', amount='200'))
        self.assertEqual(Activity.objects.get(pk=response.json()['id']).payload['kind'], 'refill')

    def test_sleep_schedule_corrected_with_observed_duration_becomes_measurement(self):
        response = self.entry('sleep', record_data('sleep', minutes='', routine_title='쉬는 시간'))
        self.assertEqual(response.status_code, 200, response.content)
        record = Activity.objects.get(pk=response.json()['id'])
        self.assertEqual(record.payload['_entry_kind'], 'schedule')
        form = RecordForm(record_data('sleep', minutes='30', client_key=str(record.client_key), version=record.version),
            room=self.room, module='sleep', member=self.owner, instance=record)
        self.assertTrue(form.is_valid(), form.errors)
        services.save_activity(self.owner, 'sleep', form, record.pk)
        record.refresh_from_db()
        self.assertNotEqual(record.payload.get('_entry_kind'), 'schedule')
        self.assertEqual(Decimal(record.payload['minutes']), 30)

    def test_disabled_module_cannot_receive_new_records_but_keeps_history(self):
        record = self.make('weight')
        self.room.module_settings.filter(key='weight').update(enabled=False)
        response = self.entry('weight', record_data('weight'))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(Activity.objects.filter(module='weight').count(), 1)
        self.assertEqual(self.client.get(reverse('record_detail', args=[self.room.pk, record.pk])).status_code, 200)

    def test_automatic_stock_is_estimated_until_a_later_physical_count(self):
        from care.inventory.ledger import ledger, records_for
        from care.presentation.dashboard import today_tiles
        self.product.stock_item, self.product.stock_unit = '검증 사료', 'g'
        self.product.save()
        self.make('inventory', item='검증 사료', quantity='1000', unit='g')
        food = self.make('meal', product=str(self.product.pk), quantity='60',
                         occurred_at=(timezone.localtime()-timedelta(hours=1)).isoformat())
        food.payload['_provenance'] = {'source':'automatic','time_basis':'scheduled'}
        food.save(update_fields=['payload'])
        item = ledger(records_for(self.room))['items'][0]
        self.assertEqual(item['balance'], 940)
        self.assertTrue(item['estimated'])
        tile = today_tiles(self.owner,[{'spec':MODULES['meal']}],[food])[0]['tile']
        self.assertEqual(tile['caption'],'자동 기록 · 수행 미확인')
        self.assertEqual(tile['unit'],'건')
        self.make('inventory', item='검증 사료', movement='set', quantity='900', unit='g',
                  occurred_at=(timezone.localtime()-timedelta(minutes=30)).isoformat())
        item = ledger(records_for(self.room))['items'][0]
        self.assertEqual(item['balance'],900)
        self.assertFalse(item['estimated'])

    def test_overview_preserves_historical_end_and_design_on_period_switch(self):
        end = services.local_date(self.room)-timedelta(days=12)
        url = reverse('overview', args=[self.room.pk])
        response = self.client.get(url, {'end':end.isoformat(), 'days':7, 'design':'4'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['report']['end'], end)
        self.assertContains(response, 'data-layout="A"', count=1)
        self.assertTrue(all('design=' not in p['url'] and end.isoformat() in p['url']
                            for p in response.context['report']['periods']))
        self.assertEqual(self.client.get(url, {'end':'invalid'}).status_code, 400)

    def test_all_six_designs_read_the_same_live_results(self):
        today = services.local_date(self.room)
        for age, weight in ((5,'8'),(2,'8.2')):
            self.make('weight', weight=weight, occurred_at=(timezone.localtime()-timedelta(days=age)).isoformat())
        url = reverse('overview', args=[self.room.pk])
        cards = None
        for design in ('1','2','3','4','5','6'):
            response = self.client.get(url, {'design':design})
            self.assertEqual(response.status_code, 200)
            actual = response.context['integrated']['cards']
            self.assertEqual(len(actual),5)
            if cards is None:
                cards = actual
            self.assertEqual(actual, cards)
        data = self.client.get(url, {'format':'json'}).json()
        self.assertEqual(len(data['integrated']['cards']),5)
        self.assertEqual(data['period']['end'], (today-timedelta(days=1)).isoformat())


def module_roundtrip(module):
    def test(self):
        data = record_data(module, note='저장·재조회·수정·취소 검증')
        response = self.entry(module, data)
        self.assertEqual(response.status_code, 200, response.content)
        record = Activity.objects.get(pk=response.json()['id'])
        for spec in MODULES[module].fields:
            if spec.key not in data or data[spec.key] in ('', None):
                continue
            expected, actual = data[spec.key], record.payload[spec.key]
            if spec.kind=='number':
                self.assertEqual(Decimal(str(actual)), Decimal(str(expected)), spec.key)
            else:
                self.assertEqual(str(actual), str(expected), spec.key)
        replay = self.entry(module, data)
        self.assertEqual(replay.status_code,200,replay.content)
        self.assertEqual(replay.json()['id'], str(record.pk))
        self.assertFalse(replay.json()['created'])
        self.assertEqual(record.revisions.count(),1)
        edit = {**data, 'client_key':str(record.client_key), 'version':record.version, 'note':'수정 후 저장된 값'}
        response = self.client.post(reverse('record_edit',args=[self.room.pk,record.pk]),edit)
        self.assertEqual(response.status_code,302,response.content)
        record.refresh_from_db()
        self.assertEqual(record.note,'수정 후 저장된 값')
        self.assertEqual(record.revisions.count(),2)
        response = self.client.post(reverse('record_cancel',args=[self.room.pk,record.pk]),
                                    {'version':record.version,'reason':'실수한 기록을 취소'})
        self.assertEqual(response.status_code,302,response.content)
        record.refresh_from_db()
        self.assertTrue(record.voided)
        self.assertEqual(record.revisions.count(),3)
    return test


for module in SELECTABLE_MODULES:
    setattr(CompleteModuleRecordsTests, 'test_actual_entry_roundtrip_'+module, module_roundtrip(module))
