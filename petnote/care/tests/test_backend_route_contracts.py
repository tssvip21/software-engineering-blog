"""HTTP authorization and failure recovery against isolated test accounts."""
import json
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from unittest import skipUnless
from unittest.mock import Mock, patch

from django import forms
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection, connections
from django.shortcuts import get_object_or_404
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from care import services
from care.demo_fixtures import record_data
from care.forms import RecordForm, RoomForm
from care.inventory.ledger import ledger, records_for
from care.models import (
    Activity, ActivityRevision, ActionReceipt, AuditEvent, GoogleAccount,
    Invitation, Membership, ModuleConfigVersion, ModuleGroup, ModuleSetting, Product, RecordPreset,
    Room, Routine, RoutineItem, RoutineRun, RoutineVersion,
)
from care.tests.test_functional import CareCase
from care.urls import urlpatterns


def error_summary(response):
    """Keep assertions useful without copying HTML or session form tokens."""
    try:
        form = response.context['form']
    except (TypeError, KeyError):
        return f'HTTP {response.status_code}'
    return form.errors.as_json() if form is not None else f'HTTP {response.status_code}'


class BackendRouteAuthorizationTests(CareCase):
    def test_room_routes_reject_foreign_and_removed_identities_before_target_input(self):
        record = self.make('meal', note='isolated-private-record-marker')
        self.member.active = False
        self.member.save(update_fields=['active'])
        clients = {
            'anonymous': Client(),
            'foreign-household': self.client_for(self.other_room.members.get(role='owner')),
            'removed-member': self.client_for(self.member),
        }

        def stored_state():
            return {model.__name__: list(model.objects.order_by('pk').values())
                    for model in (Room, Membership, Activity, ActivityRevision, ActionReceipt, AuditEvent)}

        before = stored_state()
        checked = set()
        for pattern in urlpatterns:
            converters = pattern.pattern.converters
            if 'room_id' not in converters:
                continue
            args = {key: self.room.pk if key == 'room_id' else
                    'meal' if key == 'module' else 'living' if key == 'category' else uuid.uuid4()
                    for key in converters}
            if 'activity_id' in args:
                args['activity_id'] = record.pk
            url = reverse(pattern.name, kwargs=args)
            for identity, client in clients.items():
                statuses = []
                for method in ('get', 'post'):
                    with self.subTest(route=pattern.name, identity=identity, method=method):
                        response = getattr(client, method)(url, {'invalid': 'synthetic'} if method == 'post' else {})
                        self.assertIn(response.status_code, (404, 405), error_summary(response))
                        self.assertFalse(b'isolated-private-record-marker' in response.content, 'Private record marker was disclosed')
                        statuses.append(response.status_code)
                self.assertIn(404, statuses, f'{pattern.name} did not exercise a supported HTTP method')
            checked.add(pattern.name)
        self.assertTrue({'today', 'record_new', 'record_detail', 'record_edit', 'record_cancel',
                         'member_change', 'room_settings', 'preferences', 'group_config',
                         'routine_link', 'automation_apply'} <= checked)
        self.assertEqual(stored_state(), before)

    def test_invitation_revocation_http_roles_and_revoked_join_preserve_existing_members(self):
        create_url = reverse('invitation_create', args=[self.room.pk])
        before_members = list(Membership.objects.order_by('pk').values())
        created = self.client.post(create_url, {'hours': '24', 'max_uses': '1'})
        self.assertEqual(created.status_code, 302)
        invite = Invitation.objects.get(room=self.room)
        token = self.client.session['created_invitation']['url'].rsplit('#', 1)[-1]
        revoke_url = reverse('invitation_revoke', args=[self.room.pk, invite.pk])
        for actor in (self.admin, self.member, self.guest):
            with self.subTest(role=actor.role, authenticated=actor.user_id is not None):
                client = self.client_for(actor)
                self.assertEqual(client.post(create_url, {'hours': '24', 'max_uses': '1'}).status_code, 403)
                self.assertEqual(client.post(revoke_url).status_code, 403)
        outsider = self.client_for(self.other_room.members.get(role='owner'))
        self.assertEqual(outsider.post(revoke_url).status_code, 404)
        self.assertEqual(self.client.get(revoke_url).status_code, 405)
        invite.refresh_from_db()
        self.assertFalse(invite.revoked)
        self.assertEqual(Invitation.objects.filter(room=self.room).count(), 1)
        self.assertEqual(self.client.post(revoke_url).status_code, 302)
        invite.refresh_from_db()
        self.assertTrue(invite.revoked)
        anonymous = Client()
        self.assertEqual(anonymous.post(reverse('join_preview'), {'token': token}).status_code, 410)
        self.assertEqual(anonymous.post(reverse('join_confirm'), {
            'token': token, 'display_name': '새 참여자', 'agree': 'on',
        }).status_code, 410)
        self.assertEqual(list(Membership.objects.order_by('pk').values()), before_members)
        self.assertEqual(invite.uses, 0)
        self.assertEqual(AuditEvent.objects.filter(room=self.room, action='invite.revoked').count(), 1)


class BackendSessionLifecycleTests(CareCase):
    def test_logout_clears_account_and_guest_sessions_without_erasing_shared_records(self):
        self.make('meal')
        self.make('water', member=self.guest)
        before_members = list(Membership.objects.order_by('pk').values())
        before_records = list(Activity.objects.order_by('pk').values())
        before_rooms = Room.objects.count()
        for actor in (self.owner, self.guest):
            with self.subTest(identity='account' if actor.user_id else 'guest'):
                client = self.client_for(actor)
                self.assertEqual(client.get(reverse('logout')).status_code, 405)
                self.assertEqual(client.get(reverse('today', args=[self.room.pk])).status_code, 200)
                response = client.post(reverse('logout'))
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.url, reverse('home'))
                self.assertNotIn('_auth_user_id', client.session)
                self.assertNotIn('guest_identity', client.session)
                self.assertEqual(client.get(reverse('today', args=[self.room.pk])).status_code, 404)
                registration = client.get(reverse('room_new'))
                self.assertEqual(registration.status_code, 302)
                self.assertEqual(registration.url, reverse('home'))
                self.assertEqual(Room.objects.count(), before_rooms)
                self.assertEqual(client.post(reverse('logout')).status_code, 302)
        self.assertTrue(list(Membership.objects.order_by('pk').values()) == before_members,
                        'Logging out changed a shared membership')
        self.assertTrue(list(Activity.objects.order_by('pk').values()) == before_records,
                        'Logging out changed a shared record')

    @override_settings(DEBUG=True, DEMO_MODE=True, LOCAL_DEMO_POSTGRES=False,
                       ROOT_URLCONF='care.tests.test_input_ui')
    def test_local_demo_login_requires_enabled_mode_and_local_origin_then_uses_existing_account(self):
        self.owner_user.username = 'demo_owner'
        self.owner_user.save(update_fields=['username'])
        record = self.make('meal', member=self.guest)
        before_record = Activity.objects.values().get(pk=record.pk)
        before_members = list(Membership.objects.order_by('pk').values())
        user_count = get_user_model().objects.count()
        client = self.client_for(self.guest)
        url = reverse('demo_login')
        for flags in ({'DEMO_MODE': False}, {'DEBUG': False}):
            with self.subTest(flags=flags), override_settings(**flags):
                self.assertEqual(client.post(url, {'identity': 'owner'}).status_code, 404)
                self.assertNotIn('_auth_user_id', client.session)
                self.assertEqual(client.session.get('guest_identity'), str(self.guest_key))
        self.assertEqual(client.post(url, {'identity': 'owner'}, REMOTE_ADDR='203.0.113.10').status_code, 404)
        with override_settings(ROOT_URLCONF='config.urls', DEBUG=False, DEMO_MODE=False):
            self.assertEqual(client.post('/demo/login/', {'identity': 'owner'}).status_code, 404)
        response = client.post(url, {'identity': 'owner'}, REMOTE_ADDR='127.0.0.1')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse('home') + '#spaces')
        self.assertEqual(client.session.get('_auth_user_id'), str(self.owner_user.pk))
        self.assertNotIn('guest_identity', client.session)
        self.assertEqual(client.get(reverse('today', args=[self.room.pk])).status_code, 200)
        self.assertEqual(get_user_model().objects.count(), user_count)
        self.assertTrue(list(Membership.objects.order_by('pk').values()) == before_members,
                        'Local demo login changed membership ownership')
        self.assertEqual(Activity.objects.values().get(pk=record.pk), before_record)


class BackendRoomLifecycleTests(CareCase):
    def protected_rows(self):
        return {model.__name__: list(model.objects.order_by('pk').values())
                for model in (Room, Membership, Activity, ActivityRevision, Invitation,
                              Product, RecordPreset, Routine, RoutineItem, RoutineRun,
                              RoutineVersion, ModuleSetting, ModuleGroup, ActionReceipt, AuditEvent)}

    def test_legacy_module_form_updates_version_and_pins_without_erasing_disabled_module_records(self):
        record = self.make('water')
        before_record = Activity.objects.values().get(pk=record.pk)
        before_history = list(record.revisions.order_by('pk').values())
        url = reverse('module_settings', args=[self.room.pk])
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        self.room.refresh_from_db()
        version, revision = self.room.settings_version, self.room.revision
        history_count = ModuleConfigVersion.objects.filter(room=self.room).count()
        before_read = self.protected_rows()
        config_url = reverse('module_config', args=[self.room.pk])
        current_config = self.client.get(config_url)
        self.assertEqual(current_config.status_code, 200)
        self.assertTrue(current_config.json()['ok'])
        self.assertEqual(current_config.json()['version'], version)
        self.assertIn('water', current_config.json()['enabled'])
        self.assertTrue(self.protected_rows() == before_read, 'Reading module settings changed stored data')
        data = {
            'enabled': ['meal', 'walk'], 'pinned': ['meal'], 'pin_config': '1',
            'order': json.dumps(list(reversed(json.loads(page.context['order_json'])))),
            'version': str(version),
        }
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse('modules', args=[self.room.pk]))
        self.room.refresh_from_db()
        self.assertEqual(self.room.settings_version, version + 1)
        self.assertEqual(self.room.revision, revision + 1)
        self.assertEqual(ModuleConfigVersion.objects.filter(room=self.room).count(), history_count + 1)
        self.assertFalse(ModuleSetting.objects.get(room=self.room, key='water').enabled)
        self.assertTrue(ModuleSetting.objects.get(room=self.room, key='meal').pinned)
        self.assertFalse(ModuleSetting.objects.get(room=self.room, key='walk').pinned)
        self.assertEqual(Activity.objects.values().get(pk=record.pk), before_record)
        self.assertTrue(list(record.revisions.order_by('pk').values()) == before_history)
        self.assertEqual(self.client.get(reverse('record_detail', args=[self.room.pk, record.pk])).status_code, 200)
        current_config = self.client.get(config_url)
        self.assertEqual(current_config.status_code, 200)
        self.assertEqual(current_config.json()['version'], version + 1)
        self.assertNotIn('water', current_config.json()['enabled'])
        before_retry = self.protected_rows()
        stale = self.client.post(url, data)
        self.assertEqual(stale.status_code, 409)
        self.assertTrue(self.protected_rows() == before_retry, 'Stale module settings changed stored data')
        self.assertEqual(ModuleConfigVersion.objects.filter(room=self.room).count(), history_count + 1)

    def test_leave_rejects_owner_and_preserves_records_while_revoking_only_departing_member(self):
        record = self.make('meal', member=self.admin, performer=str(self.admin.pk))
        before_record = Activity.objects.values().get(pk=record.pk)
        before_others = list(Membership.objects.exclude(pk=self.admin.pk).order_by('pk').values())
        url = reverse('room_leave', args=[self.room.pk])
        before = self.protected_rows()
        self.assertEqual(self.client.post(url).status_code, 400)
        self.assertTrue(self.protected_rows() == before, 'Owner refusal changed room data')
        client = self.client_for(self.admin)
        self.assertEqual(client.get(url).status_code, 405)
        response = client.post(url)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse('home'))
        self.admin.refresh_from_db()
        self.assertFalse(self.admin.active)
        self.assertEqual(self.admin.role, 'guest')
        self.assertEqual(Activity.objects.values().get(pk=record.pk), before_record)
        self.assertTrue(list(Membership.objects.exclude(pk=self.admin.pk).order_by('pk').values()) == before_others,
                        'Leaving changed another membership')
        self.assertEqual(AuditEvent.objects.filter(room=self.room, action='member.left').count(), 1)
        self.assertEqual(client.get(reverse('record_detail', args=[self.room.pk, record.pk])).status_code, 404)
        self.assertEqual(client.post(url).status_code, 404)
        self.assertEqual(self.client.get(reverse('record_detail', args=[self.room.pk, record.pk])).status_code, 200)

    def test_archive_checks_confirmation_then_hides_access_and_revokes_invites_without_erasing_history(self):
        record = self.make('meal')
        invitation, token = services.create_invitation(self.owner, 24, 3)
        before_record = Activity.objects.values().get(pk=record.pk)
        before_members = list(Membership.objects.order_by('pk').values())
        state_url = reverse('room_state', args=[self.room.pk])
        self.room.refresh_from_db()
        revision = self.room.revision
        before = self.protected_rows()
        for actor in (self.owner, self.admin, self.member, self.guest):
            response = self.client_for(actor).get(state_url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {'revision': revision})
        self.assertTrue(self.protected_rows() == before, 'State polling changed persistent room data')
        url = reverse('room_archive', args=[self.room.pk])
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(url, {'confirmation': 'incorrect synthetic name'}).status_code, 400)
        self.assertEqual(self.client_for(self.admin).post(url, {'confirmation': self.room.name}).status_code, 403)
        self.assertTrue(self.protected_rows() == before, 'Rejected archive changed stored data')
        response = self.client.post(url, {'confirmation': self.room.name})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse('home'))
        self.room.refresh_from_db()
        invitation.refresh_from_db()
        self.assertIsNotNone(self.room.archived_at)
        self.assertEqual(self.room.revision, revision + 1)
        self.assertTrue(invitation.revoked)
        self.assertEqual(invitation.uses, 0)
        self.assertEqual(Activity.objects.values().get(pk=record.pk), before_record)
        self.assertTrue(list(Membership.objects.order_by('pk').values()) == before_members,
                        'Archiving changed membership history')
        self.assertEqual(AuditEvent.objects.filter(room=self.room, action='room.archived').count(), 1)
        self.assertEqual(self.client.get(state_url).status_code, 404)
        self.assertEqual(self.client.get(reverse('record_detail', args=[self.room.pk, record.pk])).status_code, 404)
        self.assertEqual(Client().post(reverse('join_preview'), {'token': token}).status_code, 410)
        self.assertNotIn(self.room.pk, {m.room_id for m in self.client.get(reverse('home')).context['memberships']})
        self.assertIsNone(Room.objects.get(pk=self.other_room.pk).archived_at)

    def test_delete_checks_owner_and_confirmation_then_removes_only_that_rooms_dependents(self):
        record = self.make('meal', performer=str(self.admin.pk))
        routine = self.routine(('meal',))
        routine.assignee = self.admin
        routine.save(update_fields=['assignee'])
        services.link_activity(self.owner, routine.items.get().pk, services.local_date(self.room), record.pk)
        services.create_invitation(self.owner, 24, 3)
        RecordPreset.objects.create(room=self.room, module='meal', title='Deletion fixture', product=self.product)
        ActionReceipt.objects.create(room=self.room, actor=self.admin, activity=record,
                                     token=uuid.uuid4(), request_hash='a' * 64, operation='fixture')
        ModuleGroup.objects.create(room=self.room, name='Target group', keys=['meal'])
        other_owner = self.other_room.members.get(role='owner')
        other_form = RecordForm(record_data('meal'), room=self.other_room, module='meal', member=other_owner)
        self.assertTrue(other_form.is_valid(), other_form.errors.as_json())
        other_record, _ = services.save_activity(other_owner, 'meal', other_form)
        before_other = {
            'room': Room.objects.values().get(pk=self.other_room.pk),
            'members': list(Membership.objects.filter(room=self.other_room).order_by('pk').values()),
            'record': Activity.objects.values().get(pk=other_record.pk),
            'revisions': list(other_record.revisions.order_by('pk').values()),
            'audit': list(AuditEvent.objects.filter(room=self.other_room).order_by('pk').values()),
        }
        url = reverse('room_delete', args=[self.room.pk])
        before = self.protected_rows()
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(url, {'confirmation': self.room.name}).status_code, 400)
        self.assertEqual(self.client_for(self.admin).post(url, {'confirmation': self.room.name + ' 삭제'}).status_code, 403)
        self.assertTrue(self.protected_rows() == before, 'Rejected deletion changed stored data')
        response = self.client.post(url, {'confirmation': self.room.name + ' 삭제'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse('home'))
        for model in (Room, Membership, Activity, Invitation, Product, RecordPreset, Routine,
                      ModuleSetting, ModuleGroup, ActionReceipt, AuditEvent):
            lookup = {'pk': self.room.pk} if model is Room else {'room_id': self.room.pk}
            self.assertFalse(model.objects.filter(**lookup).exists(), model.__name__)
        self.assertFalse(ActivityRevision.objects.filter(activity_id=record.pk).exists())
        self.assertFalse(RoutineItem.objects.filter(routine_id=routine.pk).exists())
        self.assertFalse(RoutineVersion.objects.filter(routine_id=routine.pk).exists())
        self.assertFalse(RoutineRun.objects.filter(activity_id=record.pk).exists())
        self.assertEqual(Room.objects.values().get(pk=self.other_room.pk), before_other['room'])
        self.assertTrue(list(Membership.objects.filter(room=self.other_room).order_by('pk').values()) == before_other['members'])
        self.assertEqual(Activity.objects.values().get(pk=other_record.pk), before_other['record'])
        self.assertTrue(list(other_record.revisions.order_by('pk').values()) == before_other['revisions'])
        self.assertTrue(list(AuditEvent.objects.filter(room=self.other_room).order_by('pk').values()) == before_other['audit'])
        self.assertEqual(self.client.get(reverse('room_state', args=[self.room.pk])).status_code, 404)
        self.assertEqual(self.client_for(other_owner).get(reverse('record_detail', args=[self.other_room.pk, other_record.pk])).status_code, 200)

    def test_group_page_returns_only_room_groups_for_managers_and_does_not_mutate(self):
        own = ModuleGroup.objects.create(room=self.room, name='Local group', keys=['meal', 'walk'])
        ModuleGroup.objects.create(room=self.other_room, name='foreign-group-private-marker', keys=['water'])
        before = self.protected_rows()
        url = reverse('group_page', args=[self.room.pk])
        for actor in (self.owner, self.admin):
            client = self.client_for(actor)
            response = client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context['group_state']['groups'], [
                {'id': str(own.pk), 'name': own.name, 'keys': ['meal', 'walk']}])
            self.assertFalse(b'foreign-group-private-marker' in response.content, 'Foreign group data was disclosed')
            config = client.get(reverse('group_config', args=[self.room.pk]))
            self.assertEqual(config.status_code, 200)
            self.assertEqual(config.json(), {'ok': True, **response.context['group_state']})
        for actor in (self.member, self.guest):
            client = self.client_for(actor)
            response = client.get(url)
            self.assertEqual(response.status_code, 403)
            self.assertFalse(b'Local group' in response.content, 'Group data was disclosed to a non-manager')
            self.assertEqual(client.get(reverse('group_config', args=[self.room.pk])).status_code, 403)
        self.assertTrue(self.protected_rows() == before, 'Reading group configuration changed stored data')


class BackendPresetPrivacyTests(CareCase):
    def public_food_preset(self):
        response = self.client.post(reverse('preset_new', args=[self.room.pk, 'meal']), {
            'title': '공유 급여 설정', 'product': str(self.product.pk), 'quantity': '50',
            'unit': 'g', 'active': 'on', 'request_token': str(uuid.uuid4()),
        }, HTTP_X_TAILY_DIALOG='1')
        self.assertEqual(response.status_code, 200, error_summary(response))
        return RecordPreset.objects.get(pk=response.json()['id'])

    def test_product_category_cannot_make_a_saved_public_preset_private(self):
        preset = self.public_food_preset()
        self.product.refresh_from_db()
        before_product = Product.objects.values().get(pk=self.product.pk)
        before_preset = RecordPreset.objects.values().get(pk=preset.pk)
        before_receipts = list(ActionReceipt.objects.order_by('pk').values())
        before_audit = list(AuditEvent.objects.order_by('pk').values())
        page = self.client.get(reverse('product_edit', args=[self.room.pk, self.product.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context['form']['name'].value(), self.product.name)
        self.assertEqual(page.context['form']['category'].value(), self.product.category)
        self.assertEqual(int(page.context['form']['version'].value()), self.product.version)
        self.assertEqual(Product.objects.values().get(pk=self.product.pk), before_product)
        response = self.client.post(reverse('product_edit', args=[self.room.pk, self.product.pk]), {
            'name': 'sensitive-prescription-marker', 'category': 'medicine', 'active': 'on',
            'version': self.product.version, 'request_token': str(uuid.uuid4()),
        }, HTTP_X_TAILY_DIALOG='1')
        self.assertEqual(response.status_code, 422, error_summary(response))
        self.assertEqual(Product.objects.values().get(pk=self.product.pk), before_product)
        self.assertEqual(RecordPreset.objects.values().get(pk=preset.pk), before_preset)
        self.assertEqual(list(ActionReceipt.objects.order_by('pk').values()), before_receipts)
        self.assertEqual(list(AuditEvent.objects.order_by('pk').values()), before_audit)

    def test_legacy_private_product_link_is_hidden_on_public_preset_read_paths(self):
        preset = self.public_food_preset()
        # A previous release could persist this category change before any
        # Activity existed. Reading it must not expose the now-private product.
        Product.objects.filter(pk=self.product.pk).update(
            category='medicine', name='sensitive-prescription-marker', brand='private-brand-marker')
        guest = self.client_for(self.guest)
        listing = guest.get(reverse('record_presets', args=[self.room.pk, 'meal']))
        self.assertEqual(listing.status_code, 200)
        for marker in ('sensitive-prescription-marker', 'private-brand-marker', str(preset.pk)):
            self.assertFalse(marker.encode() in listing.content, 'Private preset data was disclosed')
        entry = guest.get(reverse('record_entry', args=[self.room.pk, 'meal']), {'preset': str(preset.pk)})
        self.assertEqual(entry.status_code, 404)
        action = guest.post(reverse('record_action', args=[self.room.pk]), {
            'token': str(uuid.uuid4()), 'operation': 'quick', 'module': 'meal', 'preset_id': str(preset.pk),
        }, content_type='application/json')
        self.assertEqual(action.status_code, 403)
        owner_listing = self.client.get(reverse('record_presets', args=[self.room.pk, 'meal']))
        self.assertEqual(owner_listing.status_code, 200)
        self.assertTrue(b'sensitive-prescription-marker' in owner_listing.content, 'Owner cannot review the existing linked product')
        Room.objects.filter(pk=self.room.pk).update(guest_sensitive=True)
        shared_listing = guest.get(reverse('record_presets', args=[self.room.pk, 'meal']))
        self.assertEqual(shared_listing.status_code, 200)
        self.assertTrue(b'sensitive-prescription-marker' in shared_listing.content, 'Explicitly shared product was hidden')
        self.assertFalse(Activity.objects.filter(room=self.room).exists())


class BackendRecordTimestampTests(CareCase):
    def rendered_input(self, url):
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        form = page.context['form']
        posted = {}
        for name, field in form.fields.items():
            value = form[name].value()
            if value is None or field.disabled:
                continue
            if isinstance(field.widget, forms.CheckboxInput):
                if value:
                    posted[name] = 'on'
            else:
                posted[name] = field.widget.format_value(value) if isinstance(field.widget, forms.DateTimeInput) else value
        return posted

    def test_note_only_edit_uses_the_rendered_form_without_reordering_stock_history(self):
        self.product.stock_item, self.product.stock_unit = '정밀도 검수 재고', 'g'
        self.product.save(update_fields=['stock_item', 'stock_unit'])
        received_at = timezone.localtime().replace(second=20, microsecond=100000) - timedelta(minutes=2)
        used_at = received_at + timedelta(seconds=15, microseconds=345678)
        self.make('inventory', item=self.product.stock_item, unit='g', movement='in', quantity='100',
                  occurred_at=received_at.isoformat())
        record = self.make('meal', product=str(self.product.pk), quantity='40', consumed='40',
                           occurred_at=used_at.isoformat())
        before_nutrition = record.nutrition
        url = reverse('record_edit', args=[self.room.pk, record.pk])
        posted = self.rendered_input(url)
        posted['note'] = '메모만 수정했어요.'
        response = self.client.post(url, posted, HTTP_X_TAILY_DIALOG='1')
        self.assertEqual(response.status_code, 200, error_summary(response))
        record.refresh_from_db()
        self.assertEqual(record.occurred_at, used_at)
        self.assertEqual(record.note, posted['note'])
        self.assertEqual(record.nutrition, before_nutrition)
        balance = next(row for row in ledger(records_for(self.room))['items'] if row['name'] == self.product.stock_item)
        self.assertEqual(balance['balance'], Decimal('60'))

        changed_minute = used_at.replace(second=0, microsecond=0) + timedelta(minutes=1)
        posted = self.rendered_input(url)
        posted['occurred_at'] = changed_minute.strftime('%Y-%m-%dT%H:%M')
        changed = self.client.post(url, posted, HTTP_X_TAILY_DIALOG='1')
        self.assertEqual(changed.status_code, 200, error_summary(changed))
        record.refresh_from_db()
        self.assertEqual(record.occurred_at, changed_minute)

        changed_second = changed_minute.replace(second=23)
        posted = self.rendered_input(url)
        posted['occurred_at'] = changed_second.strftime('%Y-%m-%dT%H:%M:%S')
        changed = self.client.post(url, posted, HTTP_X_TAILY_DIALOG='1')
        self.assertEqual(changed.status_code, 200, error_summary(changed))
        record.refresh_from_db()
        self.assertEqual(record.occurred_at, changed_second)

    def test_note_only_timer_edit_retains_both_instants_and_calculated_duration(self):
        started = timezone.localtime().replace(second=10, microsecond=123456) - timedelta(minutes=4)
        ended = started + timedelta(minutes=1, seconds=15, microseconds=789012)
        record = self.make('walk', occurred_at=started.isoformat(), ended_at=ended.isoformat())
        recorded_minutes = record.payload['minutes']
        url = reverse('record_edit', args=[self.room.pk, record.pk])
        posted = self.rendered_input(url)
        posted['note'] = '산책 메모만 수정했어요.'
        response = self.client.post(url, posted, HTTP_X_TAILY_DIALOG='1')
        self.assertEqual(response.status_code, 200, error_summary(response))
        record.refresh_from_db()
        self.assertEqual(record.occurred_at, started)
        self.assertEqual(record.ended_at, ended)
        self.assertEqual(record.payload['minutes'], recorded_minutes)

        explicit_end = ended.replace(second=40, microsecond=0)
        posted = self.rendered_input(url)
        posted['ended_at'] = explicit_end.strftime('%Y-%m-%dT%H:%M:%S')
        response = self.client.post(url, posted, HTTP_X_TAILY_DIALOG='1')
        self.assertEqual(response.status_code, 200, error_summary(response))
        record.refresh_from_db()
        self.assertEqual(record.occurred_at, started)
        self.assertEqual(record.ended_at, explicit_end)


@override_settings(GOOGLE_CONFIGURED=True, GOOGLE_CLIENT_ID='isolated-client', GOOGLE_CLIENT_SECRET='isolated-secret')
class BackendAuthenticationRecoveryTests(CareCase):
    def start_attempt(self, client):
        response = client.post(reverse('google_start'))
        self.assertEqual(response.status_code, 302)
        return client.session['google_login']

    def test_malformed_token_exchange_preserves_guest_and_allows_a_fresh_login(self):
        client = self.client_for(self.guest)
        client.raise_request_exception = False
        record = self.make('meal', member=self.guest)
        before_record = Activity.objects.values().get(pk=record.pk)
        before_guest = Membership.objects.values().get(pk=self.guest.pk)
        users_before = get_user_model().objects.count()
        for body in (None, []):
            with self.subTest(provider_body=body):
                attempt = self.start_attempt(client)
                exchange = Mock()
                exchange.raise_for_status.return_value = None
                exchange.json.return_value = body
                with patch('care.services.google_identity.requests.post', return_value=exchange), \
                        patch('care.services.google_identity.id_token.verify_oauth2_token') as verify:
                    response = client.get(reverse('google_callback'), {'code': 'isolated-code', 'state': attempt['state']})
                self.assertEqual(response.status_code, 400)
                verify.assert_not_called()
                self.assertNotIn('_auth_user_id', client.session)
                self.assertNotIn('google_login', client.session)
                self.assertEqual(Activity.objects.values().get(pk=record.pk), before_record)
                self.assertEqual(Membership.objects.values().get(pk=self.guest.pk), before_guest)
                self.assertEqual(get_user_model().objects.count(), users_before)
                self.assertFalse(GoogleAccount.objects.exists())

        attempt = self.start_attempt(client)
        exchange = Mock()
        exchange.raise_for_status.return_value = None
        exchange.json.return_value = {'id_token': 'isolated-signed-token'}
        claims = {'sub': 'isolated-recovery-subject', 'email_verified': True, 'name': '검수 보호자',
                  'nonce': attempt['nonce'], 'iss': 'https://accounts.google.com',
                  'iat': time.time() - 1, 'exp': time.time() + 600, 'azp': settings.GOOGLE_CLIENT_ID}
        with patch('care.services.google_identity.requests.post', return_value=exchange), \
                patch('care.services.google_identity.id_token.verify_oauth2_token', return_value=claims):
            response = client.get(reverse('google_callback'), {'code': 'isolated-fresh-code', 'state': attempt['state']})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse('home') + '#spaces')
        account = GoogleAccount.objects.get(subject=claims['sub'])
        self.guest.refresh_from_db()
        record.refresh_from_db()
        self.assertEqual(self.guest.user_id, account.user_id)
        self.assertEqual(record.author_id, self.guest.pk)
        self.assertEqual(self.guest.role, 'guest')


@skipUnless(connection.vendor == 'postgresql', 'Requires independent PostgreSQL connections')
class BackendMembershipRaceTests(TransactionTestCase):
    def setUp(self):
        User = get_user_model()
        self.owner_user = User.objects.create_user(username='route-race-owner')
        target_user = User.objects.create_user(username='route-race-target')
        form = RoomForm({'name': '독립 경합 공간', 'species': 'cat', 'timezone': 'Asia/Seoul'})
        self.assertTrue(form.is_valid(), form.errors)
        self.room = services.create_room(self.owner_user, form)
        self.owner = self.room.members.get(role='owner')
        self.target = Membership.objects.create(room=self.room, user=target_user, role='guest', display_name='검수 참여자')

    def test_removal_between_http_target_check_and_role_change_is_a_handled_conflict(self):
        checked, resume = threading.Event(), threading.Event()
        pending = Client(raise_request_exception=False)
        pending.force_login(self.owner_user)
        winner = Client()
        winner.force_login(self.owner_user)
        url = reverse('member_change', args=[self.room.pk, self.target.pk])

        def interleaved_lookup(*args, **kwargs):
            result = get_object_or_404(*args, **kwargs)
            if threading.current_thread().name.startswith('membership-pending'):
                checked.set()
                if not resume.wait(15):
                    raise AssertionError('The independent remove request did not finish')
            return result

        def promote_after_lookup():
            close_old_connections()
            try:
                return pending.post(url, {'action': 'promote'}, HTTP_X_TAILY_UI='1')
            finally:
                connections.close_all()

        with patch('care.views.members.get_object_or_404', side_effect=interleaved_lookup), \
                ThreadPoolExecutor(max_workers=1, thread_name_prefix='membership-pending') as executor:
            future = executor.submit(promote_after_lookup)
            try:
                self.assertTrue(checked.wait(15), 'Pending request did not reach the checked target')
                removed = winner.post(url, {'action': 'remove'}, HTTP_X_TAILY_UI='1')
                self.assertEqual(removed.status_code, 200, error_summary(removed))
            finally:
                resume.set()
            conflict = future.result(timeout=20)
        self.assertEqual(conflict.status_code, 409, error_summary(conflict))
        self.assertFalse(conflict.json()['ok'])
        self.target.refresh_from_db()
        self.owner.refresh_from_db()
        self.assertFalse(self.target.active)
        self.assertEqual(self.target.role, 'guest')
        self.assertEqual(self.owner.role, 'owner')
        self.assertTrue(self.owner.active)
        self.assertEqual(AuditEvent.objects.filter(room=self.room, action='member.remove').count(), 1)
        self.assertFalse(AuditEvent.objects.filter(room=self.room, action='member.promote').exists())

    def test_last_invitation_use_allows_only_one_simultaneous_http_join(self):
        invite, token = services.create_invitation(self.owner, 24, 1)
        checked = threading.Barrier(2)
        clients = [Client(raise_request_exception=False), Client(raise_request_exception=False)]
        original_get = services.get_invitation
        before_members = set(Membership.objects.filter(room=self.room).values_list('pk', flat=True))

        def simultaneous_preview(value, *args, **kwargs):
            result = original_get(value, *args, **kwargs)
            checked.wait(timeout=15)
            return result

        def join(index):
            close_old_connections()
            try:
                response = clients[index].post(reverse('join_confirm'), {
                    'token': token, 'display_name': f'동시 참여자 {index}', 'agree': 'on',
                })
                return index, response.status_code
            finally:
                connections.close_all()

        with patch('care.views.members.services.get_invitation', side_effect=simultaneous_preview), \
                ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(join, range(2)))
        winners = [index for index, status in outcomes if status == 302]
        losers = [index for index, status in outcomes if status in (400, 410)]
        self.assertEqual(len(winners), 1, outcomes)
        self.assertEqual(len(losers), 1, outcomes)
        invite.refresh_from_db()
        self.assertEqual(invite.uses, 1)
        joined = Membership.objects.filter(room=self.room).exclude(pk__in=before_members)
        self.assertEqual(joined.count(), 1)
        self.assertEqual(joined.get().role, 'guest')
        self.assertTrue(joined.get().active)
        self.assertEqual(AuditEvent.objects.filter(room=self.room, action='member.joined').count(), 1)
        self.assertEqual(clients[winners[0]].get(reverse('today', args=[self.room.pk])).status_code, 200)
        self.assertEqual(clients[losers[0]].get(reverse('today', args=[self.room.pk])).status_code, 404)
