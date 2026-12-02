"""Contracts across record, routine, inventory and statistics pages for synthetic rooms."""
import json
import uuid
from datetime import timedelta
from decimal import Decimal

from django.test import Client
from django.urls import get_resolver, reverse
from django.utils import timezone

from care import services
from care.demo_fixtures import record_data
from care.inventory.supplies import filter_rows, visible_records
from care.models import ActionReceipt, Activity, ActivityRevision, RoutineVersion
from care.services.record_actions import perform
from care.services.record_visibility import SHARED_TITLE

from .test_functional import CareCase


class RecordWorkflowTests(CareCase):
    def endpoint(self, name, *args):
        return reverse('api_v1:' + name, args=(self.room.pk, *args))

    def data(self, response, status=200):
        self.assertEqual(response.status_code, status, response.content[:300])
        self.assertEqual(response.json()['api_version'], 1)
        return response.json()['data']

    def post(self, url, body, client=None, **headers):
        return (client or self.client).post(url, body, content_type='application/json', **headers)

    def new(self, module, **fields):
        values = record_data(module, **fields)
        return {'module': module, 'request_token': values.pop('client_key'), 'fields': values}

    def test_discovered_room_contracts_require_current_membership_before_read_or_mutation(self):
        anon = Client()
        outsider = self.client_for(self.other_room.members.get(role='owner'))
        self.make('weight', note='합성 공간의 기록')
        original = (Activity.objects.count(), ActionReceipt.objects.count(), ActivityRevision.objects.count())
        routes = get_resolver().namespace_dict['api_v1'][1].url_patterns
        for route in routes:
            converters = route.pattern.converters
            if 'room_id' not in converters:
                continue
            kwargs = {k: uuid.uuid4() if converter.regex.startswith('[0-9a-f]') else 'weight'
                      for k, converter in converters.items()}
            kwargs['room_id'] = self.room.pk
            url = reverse('api_v1:' + route.name, kwargs=kwargs)
            for client, status in ((anon, 401), (outsider, 404)):
                for method in set(route.callback.api_methods) - {'HEAD'}:
                    with self.subTest(endpoint=route.name, status=status, method=method):
                        response = client.get(url) if method == 'GET' else self.post(url, {}, client)
                        self.assertEqual(response.status_code, status)
                        self.assertIn('error', response.json())
                        self.assertNotIn('data', response.json())
        self.assertEqual(original, (Activity.objects.count(), ActionReceipt.objects.count(), ActivityRevision.objects.count()))

    def test_csrf_bootstrap_session_expiry_and_receipt_scope(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner_user)
        url = self.endpoint('records')
        body = self.new('water')
        self.assertEqual(self.post(url, body, client).json()['error']['code'], 'csrf_failed')
        token = self.data(client.get(reverse('api_v1:session')))['csrf_token']
        first = self.data(self.post(url, body, client, HTTP_X_CSRFTOKEN=token), 201)['record']
        self.assertTrue(self.data(self.post(url, body, client, HTTP_X_CSRFTOKEN=token))['replayed'])
        client.logout()
        self.assertEqual(client.get(first['url']).status_code, 401)
        guest = self.client_for(self.guest)
        # Same-room receipt tokens are tied to the actor across action types.
        retry = {'token': body['request_token'], 'operation': 'quick', 'module': 'water', 'fields': {}}
        self.assertEqual(self.post(self.endpoint('action'), retry, guest).status_code, 409)
        other = self.client_for(self.other_room.members.get(role='owner'))
        outer_url = reverse('api_v1:records', args=(self.other_room.pk,))
        second = self.data(self.post(outer_url, body, other), 201)['record']
        self.assertNotEqual(second['id'], first['id'])
        self.assertEqual(other.get(first['url']).status_code, 404)
        self.make('water')
        page = self.data(guest.get(url, {'limit': 1}))
        self.assertTrue(page['next_cursor'])
        services.change_member(self.owner, self.guest.pk, 'remove', True)
        self.assertEqual(guest.get(url, {'limit': 1, 'cursor': page['next_cursor']}).status_code, 404)
        self.assertEqual(guest.get(first['url']).status_code, 404)
        self.assertEqual(self.post(url, body, guest).status_code, 404)

    def test_mixed_routine_inherited_names_and_notes_across_interfaces(self):
        # The room previously shared sensitive modules. The author remains entitled
        # to edit their record after sharing is narrowed.
        self.room.guest_sensitive = True
        self.room.save(update_fields=['guest_sensitive'])
        routine = self.routine(('sleep', 'medication'))
        version = routine.versions.first()
        title, private_note = '합성비공개루틴', '합성비공개복약메모'
        version.snapshot.update(name=title, note=private_note)
        version.save(update_fields=['snapshot'])
        item = routine.items.get(module='sleep')
        day = services.local_date(self.room).isoformat()
        req = {'operation': 'routine_done', 'module': 'sleep', 'routine_item': str(item.pk),
               'date': day, 'token': str(uuid.uuid4()), 'fields': {}}
        made = perform(self.guest, req)
        row = Activity.objects.get(pk=made['id'])
        self.assertEqual(row.note, private_note)
        self.assertEqual(row.payload['routine_title'], title)
        # A second definition on the same date removes the private module and
        # changes its note. A saved record must still use the definition at entry.
        public_snapshot = {**version.snapshot, 'name': '공개 일정', 'note': '새 일정 안내',
                           'items': [entry for entry in version.snapshot['items'] if entry['module'] == 'sleep']}
        RoutineVersion.objects.create(routine=routine, effective_on=version.effective_on, snapshot=public_snapshot)
        self.room.guest_sensitive = False
        self.room.save(update_fields=['guest_sensitive'])
        guest = self.client_for(self.guest)
        detail = self.endpoint('record', row.pk)
        html = reverse('records', args=(self.room.pk,))
        day_filter = {'start': day, 'end': day}
        urls = [(self.endpoint('records'), {}), (self.endpoint('record-categories'), {}), (detail, {}),
                (self.endpoint('record-history', row.pk), {}), (self.endpoint('record-edit-schema', row.pk), {}),
                (self.endpoint('statistics'), day_filter), (self.endpoint('statistics-module', 'sleep'), day_filter),
                (self.endpoint('module-board'), {}), (self.endpoint('timeline'), {'day': day}),
                (self.endpoint('routine-schedule'), {'date': day}), (self.endpoint('today'), {}),
                (self.endpoint('notices'), {})]
        for url, params in urls:
            with self.subTest(url=url):
                view = json.dumps(self.data(guest.get(url, params)), ensure_ascii=False)
                for hidden in (title, private_note):
                    self.assertNotIn(hidden, view)
        old = self.data(self.client.get(detail))['record']
        self.assertEqual((old['note'], old['fields']['routine_title']), (private_note, title))
        shown = self.data(guest.get(detail))['record']
        self.assertEqual((shown['note'], shown['fields']['routine_title']), ('', SHARED_TITLE))
        for url in (html, reverse('record_detail', args=(self.room.pk, row.pk)), reverse('record_edit', args=(self.room.pk, row.pk))):
            page = guest.get(url, {'layout': 'desktop'})
            for hidden in (title, private_note):
                self.assertNotContains(page, hidden)
        for term in (title, private_note):
            self.assertFalse(self.data(guest.get(self.endpoint('records'), {'q': term}))['records'])
            self.assertEqual(self.data(guest.get(self.endpoint('record-categories'), {'q': term}))['count'], 0)
            page = guest.get(html, {'q': term})
            # The search box echoes the user's query. Check actual matches separately.
            self.assertEqual(sum(cat['count'] for cat in page.context['record_categories']), 0)
        shared = self.data(guest.get(self.endpoint('records'), {'q': SHARED_TITLE}))['records']
        self.assertEqual([record['id'] for record in shared], [str(row.pk)])
        self.assertEqual(perform(self.guest, req)['routine_title'], SHARED_TITLE)
        change = {'request_token': str(uuid.uuid4()), 'version': 1, 'fields': {'edit_reason': '다른 항목 확인'}}
        self.data(self.post(detail, change, guest))
        row.refresh_from_db()
        self.assertEqual((row.note, row.payload['routine_title']), (private_note, title))
        changed = {'request_token': str(uuid.uuid4()), 'version': 2, 'fields': {'note': '직접 적은 휴식 메모'}}
        self.data(self.post(detail, changed, guest))
        self.assertEqual(len(self.data(guest.get(self.endpoint('records'), {'q': '직접 적은'}))['records']), 1)
        self.assertEqual(self.data(guest.get(detail))['record']['note'], '직접 적은 휴식 메모')

    def test_categories_match_html_all_filters_and_do_not_match_unknown_metadata(self):
        chosen = self.make('weight', member=self.guest, note='내가 입력한 측정 메모')
        for _ in range(3):
            self.make('weight', note='다른 사람이 입력한 메모')
        self.make('medication', note='내가 입력한 측정 메모')
        other = self.make('water', member=self.guest)
        other.payload.update(_server_field='검색에서제외할내부값', routine_title='다른모듈에만있는필드',
                             container={'imported': '과거중첩내부값'})
        other.save(update_fields=['payload'])
        client = self.client_for(self.guest)
        day = services.local_date(self.room).isoformat()
        params = {'q': '측정', 'author': str(self.guest.pk), 'start': day, 'end': day}
        categories = self.endpoint('record-categories')
        public = self.data(client.get(categories, params))
        page = client.get(reverse('records', args=(self.room.pk,)), {**params, 'layout': 'desktop'})
        self.assertEqual(public['count'], 1)
        self.assertEqual([(c['key'], c['count']) for c in public['categories']],
                         [(c['key'], c['count']) for c in page.context['record_sections']])
        preview_ids = [row['id'] for c in public['categories'] for row in c['recent']]
        self.assertEqual(preview_ids, [str(chosen.pk)])
        self.assertEqual(preview_ids, [str(row.pk) for c in page.context['record_sections'] for row in c['recent']])
        selected = self.data(client.get(categories, {'category': 'activity'}))
        self.assertEqual(selected['count'], 0)
        self.assertEqual(sum(cat['count'] for cat in selected['categories']), 5)
        self.assertTrue(all(cat['match_count'] == 0 and not cat['recent'] for cat in selected['categories']))
        self.assertEqual(client.get(categories, {'category': '???'}).status_code, 400)
        for term in ('검색에서제외할내부값', '다른모듈에만있는필드', '과거중첩내부값'):
            self.assertEqual(self.data(client.get(categories, {'q': term}))['count'], 0)
            html = client.get(reverse('records', args=(self.room.pk,)), {'q': term})
            self.assertEqual(sum(c['count'] for c in html.context['record_sections']), 0)

    def test_malformed_stock_without_label_is_manager_correctable_and_never_counts_for_guests(self):
        proper = self.make('inventory', item='공개 재고')
        bad = [Activity.objects.create(room=self.room, author=self.owner, module='inventory',
                                       occurred_at=timezone.now() - timedelta(minutes=5), payload=p)
               for p in ([], {'item': ['legacy']}, {'item': {}}, {'item': '  '}, {'item': None})]
        guest = self.client_for(self.guest)
        query = visible_records(self.guest, Activity.objects.filter(module='inventory'))
        self.assertEqual(list(query.values_list('pk', flat=True)), [proper.pk])
        self.assertEqual([r.pk for r in filter_rows(self.guest, [*bad, proper])], [proper.pk])
        public = self.data(guest.get(self.endpoint('records'), {'module': 'inventory', 'limit': 1}))
        self.assertEqual([r['id'] for r in public['records']], [str(proper.pk)])
        self.assertIsNone(public['next_cursor'])
        self.assertEqual(self.data(guest.get(self.endpoint('record-categories')))['count'], 1)
        for row in bad:
            self.assertEqual(guest.get(self.endpoint('record', row.pk)).status_code, 403)
            self.assertEqual(self.client.get(self.endpoint('record', row.pk)).status_code, 200)
        # Ordinary writes still require a healthy ledger. A manager can fix one
        # malformed original at a time, while other historic issues remain visible.
        pending = self.post(self.endpoint('records'), self.new('inventory', item='새 품목'))
        self.assertEqual(pending.status_code, 422)
        repair = {'request_token': str(uuid.uuid4()), 'version': 1, 'fields': {
            'item': '복구된 공개 품목', 'movement': 'set', 'quantity': '2', 'unit': 'piece'}}
        repaired = self.data(self.post(self.endpoint('record', bad[0].pk), repair))['record']
        self.assertEqual(repaired['fields']['item'], '복구된 공개 품목')
        self.assertTrue(self.data(guest.get(self.endpoint('record', bad[0].pk)))['record'])
        self.assertFalse(self.data(guest.get(self.endpoint('record-history', bad[0].pk)))['revisions'])
        for row in bad[1:]:
            cancelled = self.data(self.post(self.endpoint('record-cancel', row.pk), {
                'request_token': str(uuid.uuid4()), 'version': 1, 'reason': '입력값 복원 불가'}))['record']
            self.assertTrue(cancelled['cancelled'])
        self.data(self.post(self.endpoint('records'), self.new('inventory', item='새 품목')), 201)

    def test_offered_food_stock_and_measured_intake_remain_distinct_through_retries(self):
        product = self.product
        product.stock_item, product.stock_unit = '합성사료', 'g'
        product.save(update_fields=['stock_item', 'stock_unit'])
        self.make('inventory', item=product.stock_item, movement='set', quantity='1000', unit='g',
                  occurred_at=(timezone.now() - timedelta(hours=3)).isoformat())
        url = self.endpoint('records')
        request = self.new('meal', product=str(product.pk), quantity='60', consumed='0', unit='g')
        created = self.data(self.post(url, request), 201)['record']
        def balance():
            rows = self.data(self.client.get(self.endpoint('stock')))['items']
            return Decimal(next(item['balance'] for item in rows if item['name'] == product.stock_item))
        self.assertEqual(balance(), Decimal('940'))
        self.assertEqual(Decimal(created['nutrition']['kcal']), Decimal('0'))
        self.assertTrue(self.data(self.post(url, request))['replayed'])
        self.assertEqual(balance(), Decimal('940'))
        update = {'request_token': str(uuid.uuid4()), 'version': 1, 'fields': {'quantity': '30', 'consumed': '10'}}
        edited = self.data(self.post(created['url'], update))['record']
        self.assertEqual(Decimal(edited['nutrition']['kcal']), Decimal('38'))
        self.assertEqual(balance(), Decimal('970'))
        self.assertTrue(self.data(self.post(created['url'], update))['replayed'])
        day = services.local_date(self.room).isoformat()
        stats_url = self.endpoint('statistics-module', 'meal')
        self.assertEqual(self.data(self.client.get(stats_url, {'start': day, 'end': day}))['count'], 1)
        cancel = {'request_token': str(uuid.uuid4()), 'version': 2, 'reason': '입력 취소'}
        end = self.endpoint('record-cancel', created['id'])
        self.data(self.post(end, cancel))
        self.assertTrue(self.data(self.post(end, cancel))['replayed'])
        self.assertEqual(balance(), Decimal('1000'))
        self.assertEqual(self.data(self.client.get(stats_url, {'start': day, 'end': day}))['count'], 0)
        self.assertEqual(ActivityRevision.objects.filter(activity_id=created['id']).count(), 3)

    def test_note_only_edit_preserves_entered_stock_unit_and_historical_product_binding(self):
        product = self.product
        product.stock_item, product.stock_unit = '원래 사료통', 'g'
        product.save(update_fields=['stock_item', 'stock_unit'])
        recorded = self.data(self.post(self.endpoint('records'), self.new(
            'inventory', item=product.stock_item, movement='in', unit='kg', quantity='1', product=str(product.pk))), 201)['record']
        ident = recorded['id']
        old = Activity.objects.get(pk=ident)
        expected_supply = old.payload['_supply']
        product.name, product.stock_item, product.version = '이름이 바뀐 제품', '새 사료통', 2
        product.save(update_fields=['name', 'stock_item', 'version'])
        schema = self.data(self.client.get(recorded['edit_schema_url']))
        initial = {field['name']: field['initial'] for field in schema['fields']}
        self.assertEqual((initial['item'], initial['quantity'], initial['unit']), ('원래 사료통', '1', 'kg'))
        edit = {'request_token': str(uuid.uuid4()), 'version': 1, 'fields': {'note': '메모 보완'}}
        self.data(self.post(recorded['url'], edit))
        self.assertTrue(self.data(self.post(recorded['url'], edit))['replayed'])
        old.refresh_from_db()
        self.assertEqual(old.payload['_supply'], expected_supply)
        self.assertEqual((old.payload['item'], old.payload['quantity'], old.payload['unit']), ('원래 사료통', '1', 'kg'))
        ledger = self.data(self.client.get(self.endpoint('stock')))['items']
        self.assertEqual([(item['name'], Decimal(item['balance']), item['unit']) for item in ledger],
                         [('원래 사료통', Decimal('1000'), 'g')])
        # A disconnected or inactive product remains selectable for its existing
        # record only, and a later correction still uses the stored stock name.
        product.stock_item, product.stock_unit, product.active = '', '', False
        product.save(update_fields=['stock_item', 'stock_unit', 'active'])
        opts = self.data(self.client.get(self.endpoint('record-edit-options', ident), {'field': 'product'}))
        choice = next(item for item in opts['choices'] if item['value'] == str(product.pk))
        self.assertEqual((choice['stock_item'], choice['stock_unit']), ('원래 사료통', 'g'))
        create_opts = self.data(self.client.get(self.endpoint('record-options', 'inventory'), {'field': 'product'}))
        self.assertNotIn(str(product.pk), [item['value'] for item in create_opts['choices']])
        self.data(self.post(recorded['url'], {'request_token': str(uuid.uuid4()), 'version': 2, 'fields': {'quantity': '2'}}))
        final = self.data(self.client.get(self.endpoint('stock')))['items']
        self.assertEqual(Decimal(final[0]['balance']), Decimal('2000'))

    def test_schema_matches_visible_choices_and_boolean_input_types(self):
        previous = self.make('reproduction', kind='growth', detail='성장 기록')
        release = self.data(self.client.get(self.endpoint('record-edit-schema', previous.pk)))
        kind = next(field for field in release['fields'] if field['name'] == 'kind')
        self.assertFalse({'heat', 'egg'} & {option['value'] for option in kind['choices']})
        weight = self.data(self.client.get(self.endpoint('record-schema', 'weight')))
        fields = {field['name']: field for field in weight['fields']}
        self.assertEqual((fields['weight']['section'], fields['bcs']['section']), ('primary', 'detail'))
        self.assertEqual(fields['performer']['type'], 'select')
        self.assertIn('options_url', fields['performer'])
        wrong_note = self.new('weight', note=False)
        self.assertEqual(self.post(self.endpoint('records'), wrong_note).status_code, 422)
        product = self.product
        rec = self.data(self.post(self.endpoint('records'), self.new('meal', product=str(product.pk))), 201)['record']
        body = {'request_token': str(uuid.uuid4()), 'version': 1, 'fields': {'refresh_product': 'refresh it'}}
        self.assertEqual(self.post(rec['url'], body).status_code, 422)
        self.assertEqual(self.data(self.client.get(rec['url']))['record']['version'], 1)
