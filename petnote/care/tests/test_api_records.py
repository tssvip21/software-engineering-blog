"""Public JSON contracts driven by ordinary requests against synthetic household data."""
import json
import uuid
from datetime import timedelta
from unittest.mock import patch

from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from care import services
from care.api.records import older_than
from care.demo_fixtures import record_data
from care.models import ActionReceipt, Activity, ActivityRevision, AuditEvent, Product
from care.modules import SELECTABLE_MODULES
from care.services.record_actions import perform

from .test_functional import CareCase


class RecordApiTests(CareCase):
    def url(self, name, *args):
        return reverse('api_v1:' + name, args=[self.room.pk, *args])

    def post(self, url, body, client=None):
        return (client or self.client).post(url, data=body, content_type='application/json')

    def new(self, module, **fields):
        data = record_data(module, **fields)
        return {'request_token': data.pop('client_key'), 'module': module, 'fields': data}

    def data(self, response, status=200):
        self.assertEqual(response.status_code, status, response.content[:600])
        self.assertEqual(response.json()['api_version'], 1)
        return response.json()['data']

    def test_quick_sleep_checks_the_calculated_start_in_room_time(self):
        create = self.url('records')
        for end in ('1970-01-01T00:00', '1970-01-01T00:00:59'):
            with self.subTest(end=end):
                body = self.new('sleep', occurred_at=end, minutes='1')
                self.assertEqual(self.post(create, body).status_code, 422)
        self.assertFalse(Activity.objects.filter(room=self.room, module='sleep').exists())
        body = self.new('sleep', occurred_at='1970-01-01T00:01', minutes='1')
        created = self.data(self.post(create, body), 201)['record']
        change = {'request_token': str(uuid.uuid4()), 'version': 1, 'fields': {'note': '수면 메모'}}
        edited = self.data(self.post(created['url'], change))['record']
        self.assertEqual(edited['note'], '수면 메모')

    def test_completed_time_stays_positive_after_rounding(self):
        create = self.url('records')
        for module in ('walk', 'play', 'training'):
            with self.subTest(module=module):
                body = self.new(module, occurred_at='2024-02-29T23:59:59.970000+09:00',
                                ended_at='2024-03-01T00:00:00+09:00')
                body['mode'] = 'simple'
                self.assertEqual(self.post(create, body).status_code, 422)
                self.assertFalse(Activity.objects.filter(room=self.room, module=module).exists())
                body['fields']['ended_at'] = '2024-03-01T00:00:00.030000+09:00'
                record = self.data(self.post(create, body), 201)['record']
                change = {'request_token': str(uuid.uuid4()), 'version': 1, 'fields': {'note': '활동 수정'}}
                edited = self.data(self.post(record['url'], change))['record']
                self.assertEqual(edited['note'], '활동 수정')

    def test_all_selectable_create_read_update_history_cancel(self):
        for module in SELECTABLE_MODULES:
            with self.subTest(module=module):
                schema = self.data(self.client.get(self.url('record-schema', module)))
                names = {field['name'] for field in schema['fields']}
                self.assertTrue({'occurred_at', 'performer'} <= names)
                self.assertNotIn('client_key', names)
                created = self.data(self.post(self.url('records'), self.new(module)), 201)['record']
                ident = created['id']
                self.assertEqual(created['module'], module)
                self.assertTrue(created['can_edit'])
                self.assertEqual(self.data(self.client.get(self.url('record', ident)))['record'], created)
                editor = self.data(self.client.get(created['edit_schema_url']))
                self.assertEqual(editor['version'], 1)
                change = {'request_token': editor['request_token'], 'version': 1, 'fields': {'note': '수정 확인'}}
                edited = self.data(self.post(created['url'], change))['record']
                self.assertEqual((edited['version'], edited['note']), (2, '수정 확인'))
                self.assertEqual(edited['fields'], created['fields'])
                body = {'request_token': str(uuid.uuid4()), 'version': 2, 'reason': '입력 취소'}
                cancelled = self.data(self.post(self.url('record-cancel', ident), body))['record']
                self.assertTrue(cancelled['cancelled'])
                self.assertEqual(cancelled['cancel_reason'], '입력 취소')
                self.assertFalse(cancelled['can_edit'])
                history = self.data(self.client.get(created['history_url']))['revisions']
                self.assertEqual([rev['after']['version'] for rev in history], [3, 2, 1])
                self.assertEqual(history[1]['before']['fields'], history[0]['after']['fields'])
                self.assertIsNone(history[-1]['before'])
        self.assertFalse(self.data(self.client.get(self.url('records')))['records'])
        self.assertEqual(len(self.data(self.client.get(self.url('records'), {'status':'cancelled'}))['records']), 19)

    def test_optional_cancel_reason_and_replay(self):
        for fields in ({}, {'reason': ''}, {'reason': '   '}):
            with self.subTest(fields=fields):
                record = self.data(self.post(self.url('records'), self.new('weight')), 201)['record']
                url = self.url('record-cancel', record['id'])
                body = {'request_token': str(uuid.uuid4()), 'version': 1, **fields}
                result = self.data(self.post(url, body))['record']
                self.assertTrue(result['cancelled'])
                self.assertEqual(result['cancel_reason'], '')
                self.assertTrue(self.data(self.post(url, body))['replayed'])
                row = Activity.objects.get(pk=record['id'])
                self.assertEqual(row.revisions.count(), 2)
                self.assertEqual(row.revisions.first().reason, '기록 취소')

    def test_cancel_rejects_invalid_reason_without_changing_record(self):
        record = self.data(self.post(self.url('records'), self.new('weight')), 201)['record']
        url = self.url('record-cancel', record['id'])
        for reason in (123, '가' * 301):
            body = {'request_token': str(uuid.uuid4()), 'version': 1, 'reason': reason}
            self.assertEqual(self.post(url, body).status_code, 422)
        row = Activity.objects.get(pk=record['id'])
        self.assertFalse(row.voided)
        self.assertEqual(row.version, 1)

    def test_replay_after_edit_cancel_response_loss_and_stale_version(self):
        body = self.new('weight')
        created = self.data(self.post(self.url('records'), body), 201)['record']
        url = created['url']
        update = {'request_token': str(uuid.uuid4()), 'version': 1, 'fields': {'weight':'7'}}
        self.data(self.post(url, update))
        repeated = self.data(self.post(url, update))
        self.assertTrue(repeated['replayed'])
        self.assertFalse(repeated['changed'])
        self.assertEqual(self.data(self.post(self.url('records'), body))['record']['version'], 2)
        self.assertEqual(self.post(url, {**update, 'fields':{'weight':'9'}}).status_code, 409)
        self.assertEqual(self.post(url, {**update, 'request_token':str(uuid.uuid4())}).status_code, 409)
        self.assertEqual(self.post(url, {**update, 'request_token':body['request_token']}).status_code, 409)
        cancel = {'request_token':str(uuid.uuid4()), 'version':2, 'reason':'중복 해소'}
        self.data(self.post(self.url('record-cancel',created['id']), cancel))
        self.assertTrue(self.data(self.post(self.url('record-cancel',created['id']), cancel))['replayed'])
        self.assertTrue(self.data(self.post(self.url('records'),body))['record']['cancelled'])
        self.assertEqual((Activity.objects.count(), ActivityRevision.objects.count(), ActionReceipt.objects.count()),(1,3,3))

    def test_fingerprint_remains_bound_to_original_html_creation_after_edit(self):
        from care.forms import RecordForm
        data = record_data('weight')
        make_form = lambda body, row=None: RecordForm(body,room=self.room,module='weight',member=self.owner,instance=row)
        row, _ = services.save_activity(self.owner,'weight',make_form(data))
        original = row.fingerprint
        services.save_activity(self.owner,'weight',make_form({**data,'weight':'7','version':1},row),row.pk)
        row.refresh_from_db()
        self.assertEqual(row.fingerprint,original)
        old, changed = services.save_activity(self.owner,'weight',make_form(data))
        self.assertFalse(changed)
        self.assertEqual(old.version,2)
        with self.assertRaises(services.Conflict):
            services.save_activity(self.owner,'weight',make_form({**data,'weight':'7'}))

    def test_options_search_scope_limited_and_existing_inactive_product_still_selectable(self):
        Product.objects.bulk_create([Product(room=self.room,name=f'합성 먹이 {i:03}',category='meal') for i in range(200)])
        private = Product.objects.create(room=self.room,name='비공개 약 이름',category='medicine',stock_item='비공개 품목',stock_unit='g')
        guest = self.client_for(self.guest)
        with patch.object(Product,'from_db', wraps=Product.from_db) as loaded:
            schema=self.data(guest.get(self.url('record-schema','inventory')))
        self.assertEqual(loaded.call_count,0)
        choices=next(field for field in schema['fields'] if field['name']=='product')
        self.assertNotIn('choices',choices)
        self.assertFalse(self.data(guest.get(choices['options_url']+'&q=비공개'))['choices'])
        with patch.object(Product,'from_db',wraps=Product.from_db) as loaded:
            page=self.data(self.client.get(self.url('record-options','meal'),{'field':'product','q':'합성 먹이','limit':10}))
        self.assertLessEqual(loaded.call_count,11)
        self.assertEqual((len(page['choices']),page['next_page']),(10,2))
        product=self.product
        created=self.data(self.post(self.url('records'),self.new('meal',product=str(product.pk))),201)['record']
        product.active=False;product.save(update_fields=['active'])
        options=self.data(self.client.get(self.url('record-edit-options',created['id']),{'field':'product','q':product.name}))
        self.assertEqual(options['choices'][0]['value'],str(product.pk))
        self.assertEqual(self.post(self.url('records'),self.new('inventory',product=str(private.pk),item='비공개 품목'),guest).status_code,403)

    def test_dated_pages_use_one_room_timezone_even_if_calendar_date_is_unchanged(self):
        for value in ('4', '5'):
            self.make('weight', weight=value)
        url = self.url('records')
        params = {'module': 'weight', 'start': 'today', 'end': 'today', 'limit': 1}
        first = self.client.get(url, params)
        self.assertEqual(first['X-Petnote-Zone'], 'Asia/Seoul')
        previous = self.data(first)['next_cursor']
        self.assertIsNotNone(previous)
        self.room.timezone = 'UTC'
        self.room.save(update_fields=['timezone'])
        self.assertEqual(self.client.get(url, {**params, 'cursor': previous}).status_code, 400)
        fresh = self.client.get(url, params)
        self.assertEqual(fresh['X-Petnote-Zone'], 'UTC')
        self.assertEqual(len(self.data(fresh)['records']), 1)

    def test_today_pages_reject_changes_between_reads_and_allow_reopening(self):
        for value in ('4', '5'):
            self.make('weight', weight=value)
        url = self.url('records')
        params = {'module': 'weight', 'start': 'today', 'end': 'today', 'limit': 1}
        page = self.data(self.client.get(url, params))
        self.assertIsNotNone(page['next_cursor'])
        self.make('weight', weight='6')
        stale = self.client.get(url, {**params, 'cursor': page['next_cursor']})
        self.assertEqual(stale.status_code, 400)
        self.assertIn('다시 열어', stale.json()['error']['message'])
        fresh = self.data(self.client.get(url, {**params, 'limit': 100}))
        self.assertEqual(len(fresh['records']), 3)

    def test_today_continuation_checks_changes_during_the_read(self):
        for value in ('4', '5'):
            self.make('weight', weight=value)
        url = self.url('records')
        params = {'module': 'weight', 'start': 'today', 'end': 'today', 'limit': 1}
        page = self.data(self.client.get(url, params))

        def change_after_cursor_check(*args):
            self.make('weight', weight='6')
            return older_than(*args)

        with patch('care.api.records.older_than', side_effect=change_after_cursor_check):
            changed = self.client.get(url, {**params, 'cursor': page['next_cursor']})
        self.assertEqual(changed.status_code, 409)
        self.assertIn('다시 열어', changed.json()['error']['message'])

    def test_today_follows_the_room_clock_and_pages_do_not_cross_midnight(self):
        url = self.url('records')
        day = services.local_date(self.room)
        yesterday = day - timedelta(days=1)
        rows = [self.make('weight', weight=str(i)) for i in (10, 11, 12)]
        Activity.objects.filter(pk=rows[-1].pk).update(occurred_at=timezone.now() - timedelta(days=1))
        params = {'module': 'weight', 'start': 'today', 'end': 'today'}
        actual = self.data(self.client.get(url, params))
        self.assertEqual({r['id'] for r in actual['records']}, {str(r.pk) for r in rows[:2]})
        fixed = self.data(self.client.get(url, {'module': 'weight', 'start': str(day), 'end': str(day)}))
        self.assertEqual(actual, fixed)
        first = self.data(self.client.get(url, {**params, 'limit': 1}))
        self.assertIsNotNone(first['next_cursor'])
        with patch('care.services.local_date', return_value=yesterday):
            other_day = self.data(self.client.get(url, params))
            self.assertEqual([r['id'] for r in other_day['records']], [str(rows[-1].pk)])
            self.assertEqual(self.client.get(url, {**params, 'cursor': first['next_cursor']}).status_code, 400)
        for invalid in ({'start': ''}, {'end': ''}, {'start': str(day)}, {'end': str(day)}):
            self.assertEqual(self.client.get(url, {**params, **invalid}).status_code, 400)
        state = self.client.get(reverse('room_state', args=[self.room.pk]))
        self.assertEqual(state['X-Petnote-Day'], str(day))
        self.assertEqual(state['X-Petnote-Zone'], self.room.timezone)

    def test_scoped_cursor_handles_tied_dates_insertions_private_rows_and_invalid_filters(self):
        fixed=timezone.now()-timedelta(days=1)
        rows=[self.make('weight',weight=str(i)) for i in range(1,8)]
        Activity.objects.filter(pk__in=[r.pk for r in rows]).update(occurred_at=fixed,created_at=fixed)
        ids=sorted((str(row.pk) for row in rows),reverse=True)
        url=self.url('records')
        page=self.data(self.client.get(url,{'module':'weight','limit':3}))
        self.assertEqual([r['id'] for r in page['records']],ids[:3])
        self.make('weight',weight='19',occurred_at=timezone.now().isoformat())
        second=self.data(self.client.get(url,{'module':'weight','limit':3,'cursor':page['next_cursor']}))
        self.assertEqual([r['id'] for r in second['records']],ids[3:6])
        self.assertEqual(self.client.get(url,{'module':'meal','cursor':page['next_cursor']}).status_code,400)
        for bad in ({'limit':'101'},{'start':'not a date'},{'author':'bad'},{'cursor':'invalid'},{'status':'bad'}):
            self.assertEqual(self.client.get(url,bad).status_code,400)
        self.assertEqual(self.client_for(self.guest).get(url,{'module':'medication'}).status_code,403)
        other=self.other_room.members.first()
        self.assertEqual(self.client_for(other).get(self.url('record',ids[0])).status_code,404)
        self.assertEqual(Client().get(url).status_code,401)

    def test_sensitive_revision_and_server_metadata_are_not_disclosed(self):
        row=self.make('inventory',item='공개 사료',movement='in',quantity='1',unit='kg')
        revision=row.revisions.first()
        sensitive={'module':'inventory','version':1,'status':'done','payload':{'item':'구 약품','_supply_private':True}}
        ActivityRevision.objects.create(activity=row,actor=self.owner,before=sensitive,after=revision.after,reason='약품 사유')
        guest=self.client_for(self.guest)
        url=self.url('record-history',row.pk)
        history=self.data(guest.get(url,{'limit':1}))
        self.assertEqual(history['revisions'][0]['reason'],'기록 생성')
        self.assertIsNone(history['next_cursor'])
        self.assertNotContains(guest.get(reverse('record_detail',args=[self.room.pk,row.pk])),'약품 사유')
        self.assertIn('약품 사유',json.dumps(self.data(self.client.get(url)),ensure_ascii=False))
        row.payload['_private_debug']='테스트 내부 식별자'
        row.save(update_fields=['payload'])
        detail=self.data(guest.get(self.url('record',row.pk)))['record']
        self.assertNotIn('_private_debug',json.dumps(detail))
        self.assertNotIn('client_key',detail)
        self.assertFalse(self.data(guest.get(self.url('records'),{'q':'테스트 내부 식별자'}))['records'])
        self.assertEqual(self.post(detail['url'],{'request_token':str(uuid.uuid4()),'version':1,'fields':{'note':'변경'}},guest).status_code,403)

    def test_unknown_payload_invalid_form_and_partial_storage_failure_leave_no_record(self):
        url=self.url('records')
        invalid=self.new('weight',weight='bad')
        response=self.post(url,invalid)
        self.assertEqual(response.status_code,422)
        self.assertIn('weight',response.json()['error']['fields'])
        self.assertEqual(self.post(url,self.new('weight',_schema=7)).status_code,422)
        self.assertEqual(self.post(url,self.new('weight',weight=['4','5'])).status_code,422)
        from django.db import OperationalError
        with patch.object(ActionReceipt.objects,'create',side_effect=OperationalError('temporary test failure')):
            self.assertEqual(self.post(url,self.new('weight')).status_code,503)
        self.assertFalse(Activity.objects.exists())
        self.assertFalse(ActivityRevision.objects.exists())
        self.assertFalse(AuditEvent.objects.filter(action='activity.created').exists())

    def test_disabled_and_retired_modules_keep_read_and_edit_but_reject_creates(self):
        old=self.make('grooming')
        self.room.module_settings.filter(key='grooming').update(enabled=False)
        self.assertEqual(self.client.get(self.url('record-schema','grooming')).status_code,404)
        self.assertEqual(self.post(self.url('records'),self.new('grooming')).status_code,404)
        editor=self.data(self.client.get(self.url('record-edit-schema',old.pk)))
        self.assertEqual(editor['module'],'grooming')
        self.data(self.post(self.url('record',old.pk),{'request_token':str(uuid.uuid4()),'version':1,'fields':{'detail':'확인'}}))
        self.room.module_settings.filter(key='weight').update(enabled=False)
        self.assertEqual(self.post(self.url('records'),self.new('weight')).status_code,409)

    def test_quick_action_receipt_after_private_stock_change_rechecks_visibility(self):
        from django.core.exceptions import PermissionDenied
        self.room.guest_sensitive=True
        self.room.save(update_fields=['guest_sensitive'])
        token=str(uuid.uuid4())
        req={'token':token,'operation':'quick','module':'inventory',
             'fields':{'item':'이력된 재고','movement':'in','quantity':'1','unit':'piece'}}
        first=perform(self.guest,req)
        Product.objects.create(room=self.room,name='민감 물품',category='medicine',stock_item='이력된 재고',stock_unit='piece')
        self.room.guest_sensitive=False
        self.room.save(update_fields=['guest_sensitive'])
        with self.assertRaises(PermissionDenied):
            perform(self.guest,req)
        self.assertEqual(Activity.objects.filter(pk=first['id']).count(),1)

    def test_detail_routine_context_uses_permitted_historical_title(self):
        from care.models import RoutineRun
        routine=self.routine(('weight','medication'))
        row=self.make('weight')
        day=services.local_date(self.room)
        item=routine.items.get(module='weight')
        RoutineRun.objects.create(item=item,date=day,activity=row)
        snap=routine.versions.first()
        old_title='이 날짜의 루틴 이름'
        snap.snapshot={**snap.snapshot,'name':old_title}
        snap.save(update_fields=['snapshot'])
        owner_detail=self.data(self.client.get(self.url('record',row.pk)))['record']
        self.assertEqual(owner_detail['routine']['name'],old_title)
        guest=self.client_for(self.guest)
        self.assertEqual(self.data(guest.get(self.url('record',row.pk)))['record']['routine']['name'],'공유된 루틴 활동')
        html=guest.get(reverse('record_detail',args=[self.room.pk,row.pk]))
        self.assertContains(html,'공유된 루틴 활동')
        self.assertNotContains(html,old_title)

    def test_large_page_does_not_fetch_all_records_or_count_room(self):
        date=timezone.now()-timedelta(days=1)
        Activity.objects.bulk_create([Activity(room=self.room,author=self.owner,module='weight',occurred_at=date,
                                              payload={'weight':'4','unit':'kg'}) for _ in range(1500)])
        for member in (self.owner,self.guest):
            client=self.client_for(member)
            with self.subTest(role=member.role), CaptureQueriesContext(connection) as queries, patch.object(
                    Activity,'from_db',wraps=Activity.from_db) as loaded:
                page=self.data(client.get(self.url('records'),{'module':'weight','limit':20}))
            self.assertEqual(len(page['records']),20)
            self.assertLessEqual(loaded.call_count,21)
            self.assertFalse(any('COUNT(' in q['sql'].upper() and 'CARE_ACTIVITY' in q['sql'].upper() for q in queries))
