"""Room-scoped record reads and transactional, replayable record writes."""
import uuid
from datetime import date

from django import forms
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.urls import path, reverse
from django.utils.text import Truncator

from care import services
from care.forms import CancelForm
from care.inventory.supplies import can_see_private, hidden_stock_names, record_visible, revision_visible, visible_records
from care.models import ActionReceipt, Activity, Room
from care.modules import MODULES, payload_display, record_input_payload
from care.presentation.records import record_card, routine_reference
from care.reporting.stats import bounds
from care.services import records as record_service
from care.services.record_actions import hash_request
from care.services.record_visibility import prepare_routine_versions, shared_record_text
from care.services.record_browsing import category_counts, category_previews, search_records
from care.services.organization import CATEGORY_SCOPES

from . import record_schema
from .common import ApiProblem, form_data, invalid_form, ok, room_endpoint


def select_keys(mapping, keys):
    if not isinstance(mapping, dict):
        return {}
    return {key: mapping[key] for key in keys if key in mapping and not isinstance(mapping[key], (dict, list))}


def public_payload(module, payload):
    keys = [field.key for field in MODULES[module].fields]
    keys.extend(('routine_title', 'product_id', 'used_quantity', 'used_unit'))
    return select_keys(record_input_payload(module, payload), keys)


def nutrition_detail(nutrition):
    if not isinstance(nutrition, dict):
        return {}
    result = select_keys(nutrition, ('basis', 'grams', 'kcal'))
    snapshot = nutrition.get('snapshot')
    if isinstance(snapshot, dict):
        result['snapshot'] = select_keys(snapshot, ('id', 'name', 'brand', 'energy', 'basis', 'grams_per_piece',
                                                     'protein', 'protein_kind', 'fat', 'fat_kind', 'source', 'version'))
    if isinstance(nutrition.get('nutrients'), dict):
        result['nutrients'] = {key: select_keys(n, ('grams', 'kind'))
                               for key, n in nutrition['nutrients'].items()
                               if key in ('protein', 'fat') and isinstance(n, dict)}
    return result


def display_fields(module, payload, status):
    return [{'label': str(label), 'value': str(value)}
            for label, value in payload_display(module, payload, status=status)]


def record_data(member, row, *, detail=False, hidden=None, versions=None):
    record_card(row, member, hidden_names=hidden, versions=versions)
    result = {
        'id': str(row.pk), 'module': row.module, 'module_label': row.spec.name, 'version': row.version,
        'status': row.status, 'status_label': row.display_status, 'cancelled': row.voided,
        'occurred_at': row.occurred_at.isoformat(), 'ended_at': row.ended_at.isoformat() if row.ended_at else None,
        'summary': row.brief, 'note_preview': Truncator(row.shared_note).chars(90), 'can_edit': row.can_edit,
        'author': {'id': str(row.author_id), 'name': row.author.display_name},
        'performer': {'id': str(row.performer_id), 'name': row.performer.display_name} if row.performer_id else None,
        'url': reverse('api_v1:record', args=[member.room_id, row.pk]),
    }
    if detail:
        result.update(
            note=row.shared_note, cancel_reason=row.void_reason if row.voided else None, routine=routine_reference(row, member),
            created_at=row.created_at.isoformat(), updated_at=row.updated_at.isoformat(),
            fields=public_payload(row.module, row.shared_payload), display_fields=display_fields(row.module, row.shared_payload, row.status),
            nutrition=nutrition_detail(row.nutrition), origin=select_keys(record_input_payload(row.module, row.payload).get('_provenance') or {}, ('source', 'time_basis')),
            history_url=reverse('api_v1:record-history', args=[member.room_id, row.pk]),
            edit_schema_url=reverse('api_v1:record-edit-schema', args=[member.room_id, row.pk]) if row.can_edit else None,
        )
    return result


def cursor(scope, request, fields, *, row=None):
    scope = hash_request(scope)
    if row is not None:
        return signing.dumps([scope, [str(getattr(row, f)) for f in fields]], salt='petnote-records-v1')
    token = request.GET.get('cursor')
    if not token:
        return None
    try:
        if len(token) > 2048:
            raise ValueError()
        saved_scope, values = signing.loads(token, salt='petnote-records-v1')
        if saved_scope != scope or len(values) != len(fields):
            raise ValueError()
        return values
    except (ValueError, signing.BadSignature, TypeError):
        if request.GET.get('start') == request.GET.get('end') == 'today':
            raise ApiProblem(400, 'invalid_cursor', '목록이 바뀌었거나 주소가 맞지 않아요. 오늘 기록을 다시 열어 주세요.') from None
        raise ApiProblem(400, 'invalid_cursor', '이 목록의 다음 페이지 주소를 다시 확인해 주세요.') from None


def older_than(fields, values):
    # A timestamp by itself loses records on tied dates. The primary key is the final tiebreaker.
    result, equal = Q(), {}
    for field, value in zip(fields, values):
        result |= Q(**equal, **{field + '__lt': value})
        equal[field] = value
    return result


def filtered_records(request, member, *, navigation=False):
    params = request.GET
    modules = set(params.getlist('module'))
    for module in modules:
        services.require_module(member, module)
    permitted = set(services.visible_modules(member))
    selected = modules or permitted
    category = params.get('category')
    if category:
        if category not in CATEGORY_SCOPES:
            raise ApiProblem(400, 'invalid_query', '기록 분류를 확인해 주세요.')
        selected = selected.intersection(CATEGORY_SCOPES[category][1])
    allowed = permitted if navigation else selected
    query = Activity.objects.filter(room_id=member.room_id, module__in=allowed)
    state = params.get('status')
    if state:
        if state not in ('done', 'active', 'planned', 'cancelled'):
            raise ApiProblem(400, 'invalid_query', '기록 상태를 확인해 주세요.')
        query = query.filter(voided=True) if state == 'cancelled' else query.filter(status=state)
    cancelled = params.get('include_cancelled', '0')
    if cancelled not in ('0', '1'):
        raise ApiProblem(400, 'invalid_query', '취소 기록 포함 여부는 0 또는 1이어야 해요.')
    if cancelled == '0' and state != 'cancelled':
        query = query.filter(voided=False)
    try:
        if params.get('start') == params.get('end') == 'today':
            start = end = services.local_date(member.room)
        else:
            start = date.fromisoformat(params['start']) if params.get('start') else None
            end = date.fromisoformat(params['end']) if params.get('end') else None
        if any(day and not 1970 <= day.year < 9999 for day in (start, end)):
            raise ValueError()
        if start and end and start > end:
            raise ValueError()
        if start:
            query = query.filter(occurred_at__gte=bounds(member.room, start, start)[0])
        if end:
            query = query.filter(occurred_at__lt=bounds(member.room, end, end)[1])
        author = str(uuid.UUID(params['author'])) if params.get('author') else None
        if author:
            query = query.filter(author_id=author)
    except (ValueError, OverflowError):
        raise ApiProblem(400, 'invalid_query', '날짜와 작성자 필터를 확인해 주세요.') from None
    search = params.get('q', '').strip()
    if len(search) > 100:
        raise ApiProblem(400, 'invalid_query', '검색어는 100자까지 입력해 주세요.')
    hidden = hidden_stock_names(member) if 'inventory' in allowed else set()
    if navigation:
        query = visible_records(member, query, hidden_names=hidden)
    query = search_records(member, query, search, allowed).select_related('author', 'performer')
    scope = ['records',str(member.room_id),str(member.pk),sorted(modules),category,state,cancelled,str(start),str(end),author,search]
    if start or end:
        scope.append(member.room.timezone)
    return query, selected, hidden, scope


def list_data(request, member):
    limit = record_schema.page_number(request.GET.get('limit', 30), maximum=100)
    query, selected, hidden, scope = filtered_records(request, member)
    today = request.GET.get('start') == request.GET.get('end') == 'today'
    if today:
        # The card combines pages. Moving an older item ahead of the cursor
        # would otherwise omit it from both pages without a duplicate to detect.
        scope.append(member.room.revision)
    fields = ('occurred_at', 'created_at', 'pk')
    after = cursor(scope, request, fields)
    if after:
        query = query.filter(older_than(fields, after))
    query = query.order_by('-occurred_at', '-created_at', '-pk')
    wanted = limit + 1
    if 'inventory' in selected and not can_see_private(member):
        # A small ordered read is enough in most rooms. Only predominantly
        # private pages need a second query resolving historical stock aliases.
        batch_size = wanted + min(wanted, 10)
        batch = list(query[:batch_size])
        rows = [row for row in batch if record_visible(member, row, hidden_names=hidden)][:wanted]
        if len(rows) < wanted and len(batch) == batch_size:
            boundary = [getattr(batch[-1], field) for field in fields]
            rest = visible_records(member, query.filter(older_than(fields, boundary)), hidden_names=hidden)
            rows.extend(rest[:wanted - len(rows)])
    else:
        rows = list(query[:wanted])
    versions = prepare_routine_versions(member, ((row.module, row.payload) for row in rows[:limit]))
    response = ok({
        'records': [record_data(member, row, hidden=hidden, versions=versions) for row in rows[:limit]],
        'next_cursor': cursor(scope, request, fields, row=rows[limit - 1]) if len(rows) > limit else None,
    })
    if today and after:
        # Also catch a concurrent change after loading the membership.
        if not Room.objects.filter(pk=member.room_id, revision=member.room.revision).exists():
            raise ApiProblem(409, 'list_changed', '조회 중에 목록이 바뀌었어요. 오늘 기록을 다시 열어 주세요.')
    response['X-Petnote-Zone'] = member.room.timezone
    return response


@room_endpoint('GET')
def categories(request, member):
    base, selected, hidden, _ = filtered_records(request, member, navigation=True)
    permitted = set(services.visible_modules(member))
    groups = category_counts(base, permitted, category=request.GET.get('category'))
    matches = base.filter(module__in=selected) if selected != permitted else base
    for group in groups:
        group['match_count'] = sum(item['count'] for item in group['modules'] if item['key'] in selected)
    previews = category_previews(matches, [{**group, 'count': group['match_count']} for group in groups])
    versions = prepare_routine_versions(member, ((row.module, row.payload) for recent in previews.values() for row in recent))
    for group in groups:
        group['recent'] = [record_data(member, row, hidden=hidden, versions=versions) for row in previews.get(group['key'], ())]
    return ok({'count': sum(group['match_count'] for group in groups), 'categories': groups})


def snapshot_data(member, row, snap):
    if not snap:
        return None
    module = row.module
    result = select_keys(snap, ('version', 'occurred_at', 'ended_at', 'status', 'performer_id', 'note', 'voided', 'void_reason'))
    payload, result['note'] = shared_record_text(member, module, snap.get('payload'), snap.get('note', ''), recorded_at=row.created_at)
    result['fields'] = public_payload(module, payload)
    result['display_fields'] = display_fields(module, payload, snap.get('status'))
    result['nutrition'] = nutrition_detail(snap.get('nutrition') or {})
    return result


@room_endpoint('GET')
def history(request, member, record_id):
    row = record_schema.get_record(member, record_id)
    limit = record_schema.page_number(request.GET.get('limit', 20), maximum=100)
    scope, fields = ['history', str(member.room_id), str(member.pk), str(record_id)], ('created_at', 'pk')
    after = cursor(scope, request, fields)
    query = row.revisions.select_related('actor').order_by('-created_at', '-pk')
    if after:
        query = query.filter(older_than(fields, after))
    hidden = hidden_stock_names(member) if row.module == 'inventory' else set()
    candidates = query if row.module == 'inventory' and 'medication' not in services.visible_modules(member) else query[:limit + 1]
    rows = []
    for revision in candidates.iterator(chunk_size=limit + 1):
        if revision_visible(member, row, revision, hidden_names=hidden):
            rows.append(revision)
            if len(rows) == limit + 1:
                break
    return ok({'record_id': str(row.pk), 'revisions': [
        {'id': rev.pk, 'at': rev.created_at.isoformat(), 'actor': {'id': str(rev.actor_id), 'name': rev.actor.display_name},
         'reason': rev.reason, 'before': snapshot_data(member, row, rev.before), 'after': snapshot_data(member, row, rev.after)}
        for rev in rows[:limit]], 'next_cursor': cursor(scope, request, fields, row=rows[limit - 1]) if len(rows) > limit else None})


def input_error(name, message):
    raise ApiProblem(422, 'validation_error', message, {name: [{'code': 'invalid', 'message': message}]})


def write_info(body, operation):
    allowed = {'request_token', 'version', 'reason'} if operation == 'cancel' else (
        {'request_token', 'module', 'mode', 'fields'} if operation == 'create' else {'request_token', 'version', 'fields'})
    unknown = set(body) - allowed
    if unknown:
        input_error(sorted(unknown)[0], '지원하지 않는 요청 항목이에요.')
    try:
        token = uuid.UUID(str(body.get('request_token', '')))
    except (ValueError, TypeError, AttributeError):
        input_error('request_token', '요청마다 UUID를 한 번 만들고 재시도할 때 같은 값을 보내 주세요.')
    if operation != 'create' and (type(body.get('version')) is not int or body['version'] < 1):
        input_error('version', '확인한 기록 버전을 양의 정수로 보내 주세요.')
    if operation == 'create' and not isinstance(body.get('module'), str):
        input_error('module', '기록할 기능을 선택해 주세요.')
    if operation == 'cancel':
        if not isinstance(body.get('reason', ''), str):
            input_error('reason', '취소 이유는 문자열로 보내 주세요.')
    else:
        fields = body.get('fields')
        if not isinstance(fields, dict):
            input_error('fields', 'fields에 기록 입력값을 보내 주세요.')
        if operation == 'create' and not fields.get('occurred_at'):
            input_error('occurred_at', '기록 시각을 보내 주세요.')
        if not fields:
            input_error('fields', '수정할 항목을 하나 이상 보내 주세요.')
        for key, value in fields.items():
            if key.startswith('_') or isinstance(value, (dict, list)):
                input_error(key, '이 항목에는 단일 입력값만 보낼 수 있어요.')
    return token


def saved_response(member, row, *, created=False, changed=False, replayed=False):
    # Both a successful retry and an initial write return the current projection
    # under current access rules, without replaying historic private attributes.
    current = record_schema.get_record(member, row.pk)
    return ok({'record': record_data(member, current, detail=True), 'created': created, 'changed': changed,
               'replayed': replayed}, status=201 if created else 200)


@transaction.atomic
def write(request, member, operation, record_id=None):
    body = request.api_data
    token = write_info(body, operation)
    member = services._lock_member(member)
    op = 'v1.record.' + operation
    digest = hash_request({'target': str(record_id) if record_id else None, 'operation': op, 'input': body})
    receipt = ActionReceipt.objects.filter(room=member.room, token=token).select_related('activity').first()
    if receipt:
        if not receipt.matches(member, op, digest) or not receipt.activity_id:
            raise services.Conflict('같은 요청 번호를 다른 작업이나 입력에 사용할 수 없어요.')
        return saved_response(member, receipt.activity, replayed=True)
    row = record_schema.get_record(member, record_id) if record_id else None
    if row:
        if not services.can_edit_record(member, row):
            raise PermissionDenied()
        if row.voided or row.version != body['version']:
            raise services.Conflict('기록 상태나 버전이 바뀌었어요. 최신 기록을 확인해 주세요.')
    if operation == 'cancel':
        form = CancelForm(form_data({'version': body['version'], 'reason': body.get('reason', '')}))
        if not form.is_valid():
            return invalid_form(form)
        row = record_service._cancel_activity_locked(member, row.pk, form.cleaned_data['version'], form.cleaned_data['reason'])
        changed = True
    else:
        module = row.module if row else body['module']
        if not row:
            record_schema.require_create(member, module)
        mode = record_schema.input_mode(body.get('mode', 'simple'))
        editor = record_schema.record_form(member, module, instance=row, mode=mode)
        control_fields = {'client_key', 'version'}
        # Routine links are set at creation. Changing that target during an edit
        # would not relink the existing RoutineRun.
        if row:
            control_fields |= {'routine_item', 'routine_date'}
        for name, value in body['fields'].items():
            if name not in editor.fields or name in control_fields:
                input_error(name, '이 기능에서 수정할 수 없는 항목이에요.')
            field = editor.fields[name]
            if value is not None and not isinstance(value, str) and not isinstance(field, forms.BooleanField):
                if isinstance(value, bool) or not isinstance(field, (forms.DecimalField, forms.IntegerField)):
                    input_error(name, '이 항목에 맞는 형식으로 입력해 주세요.')
        values = {key: editor.initial[key] for key in editor.fields if key in editor.initial}
        values.update(body['fields'])
        values.update(client_key=row.client_key if row else token, version=row.version if row else None)
        form = record_schema.record_form(member, module, instance=row, mode=mode, data=form_data(values, fields=editor.fields))
        if not form.is_valid():
            return invalid_form(form)
        row, changed = record_service._save_activity_locked(member, module, form, record_id)
    ActionReceipt.objects.create(room=member.room, actor=member, operation=op, activity=row, token=token,
                                 request_hash=digest, result={'id': str(row.pk), 'version': row.version})
    return saved_response(member, row, created=operation == 'create' and changed, changed=changed)


@room_endpoint('GET', 'POST')
def records(request, member):
    return write(request, member, 'create') if request.method == 'POST' else list_data(request, member)


@room_endpoint('GET', 'POST')
def record(request, member, record_id):
    if request.method == 'POST':
        return write(request, member, 'update', record_id)
    return ok({'record': record_data(member, record_schema.get_record(member, record_id), detail=True)})


@room_endpoint('POST')
def cancel(request, member, record_id):
    return write(request, member, 'cancel', record_id)


ROOT = 'rooms/<uuid:room_id>/records/'
DETAIL = ROOT + '<uuid:record_id>/'
MODULE = 'rooms/<uuid:room_id>/modules/<slug:module>/records/'
urlpatterns = [
    path(ROOT, records, name='records'),
    path(ROOT + 'categories/', categories, name='record-categories'),
    path(DETAIL, record, name='record'),
    path(DETAIL + 'history/', history, name='record-history'),
    path(DETAIL + 'cancel/', cancel, name='record-cancel'),
    path(DETAIL + 'schema/', record_schema.schema, name='record-edit-schema'),
    path(DETAIL + 'options/', record_schema.options, name='record-edit-options'),
    path(MODULE + 'schema/', record_schema.schema, name='record-schema'),
    path(MODULE + 'options/', record_schema.options, name='record-options'),
]
