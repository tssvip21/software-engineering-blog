"""Record forms for JSON clients. Large, permission-scoped selectors are loaded on demand."""
import uuid

from django import forms
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.urls import reverse

from care import services
from care.forms import RecordForm
from care.inventory import packaging
from care.inventory.supplies import historical_package, require_record_access
from care.models import Activity
from care.modules import SELECTABLE_MODULES
from .common import ApiProblem, form_schema, ok, room_endpoint


def get_record(member, record_id):
    row = (Activity.objects.select_related('author', 'performer', 'routine_run__item__routine')
           .filter(room=member.room, pk=record_id).first())
    if row is None:
        raise Http404()
    services.require_module(member, row.module)
    require_record_access(member, row)
    return row


def require_create(member, module):
    if module not in SELECTABLE_MODULES:
        raise Http404()
    services.require_module(member, module)
    if not any(s.key == module and s.enabled for s in services.read_module_settings(member.room)):
        raise services.Conflict('현재 사용 중인 모듈을 선택해 주세요.')


def require_edit(member, row):
    if not services.can_edit_record(member, row):
        raise PermissionDenied()
    if row.voided:
        raise services.Conflict('취소한 기록은 수정할 수 없어요.')


def input_mode(mode):
    if mode not in ('simple', 'full'):
        raise ApiProblem(422, 'validation_error', '입력 방식은 simple 또는 full이어야 해요.')
    return mode


def record_form(member, module, *, instance=None, mode='simple', data=None):
    # Existing records keep the rules used to enter them, including retired modules.
    return RecordForm(data, room=member.room, module=module, member=member, instance=instance,
                      simple=instance is None and mode == 'simple', catalogue_picker=False)


def schema_context(request, member, module=None, record_id=None):
    if record_id is not None:
        row = get_record(member, record_id)
        require_edit(member, row)
        return record_form(member, row.module, instance=row)
    require_create(member, module)
    return record_form(member, module, mode=input_mode(request.GET.get('mode', 'simple')))


def options_url(member, form):
    if form.instance:
        return reverse('api_v1:record-edit-options', args=[member.room_id, form.instance.pk])
    return reverse('api_v1:record-options', args=[member.room_id, form.spec.key])


def selectable_form_schema(member, form):
    """Keep model selectors paged and preserve exact initial measurement instants."""
    selectors = {name for name, field in form.fields.items() if isinstance(field, forms.ModelChoiceField)}
    for name in selectors:
        form.fields[name].choices = []
    result = form_schema(form)
    for field in result['fields']:
        name = field['name']
        field['section'] = 'hidden' if field['hidden'] else 'detail' if name in form.detail_field_names else 'primary'
        if name in selectors:
            field['type'] = 'select'
            field['empty_label'] = form.fields[name].empty_label
            field.pop('choices', None)
            field['options_url'] = options_url(member, form) + '?field=' + name
        elif isinstance(form.fields[name], forms.ChoiceField) and isinstance(form.fields[name].widget, forms.Select):
            field['choices'] = [{'value': str(value), 'label': str(label)} for value, label in form.fields[name].widget.choices]
        if name in ('occurred_at', 'ended_at') and form.initial.get(name):
            field['initial'] = form.initial[name].isoformat()
    return result


@room_endpoint('GET')
def schema(request, member, module=None, record_id=None):
    form = schema_context(request, member, module, record_id)
    # These values travel in the write envelope. One key denotes one operation.
    form.fields.pop('client_key')
    form.fields.pop('version')
    result = selectable_form_schema(member, form)
    result.update(module=form.spec.key, mode='simple' if form.simple else 'full', timezone=member.room.timezone,
                  version=form.instance.version if form.instance else None, request_token=str(uuid.uuid4()))
    return ok(result)


def page_number(raw, *, maximum=None):
    try:
        n = int(raw)
    except (ValueError, TypeError):
        n = 0
    if n < 1 or (maximum and n > maximum):
        raise ApiProblem(400, 'invalid_query', '페이지 번호나 조회 개수를 확인해 주세요.')
    return n


@room_endpoint('GET')
def options(request, member, module=None, record_id=None):
    form = schema_context(request, member, module, record_id)
    field = request.GET.get('field')
    selector = form.fields.get(field)
    if not isinstance(selector, forms.ModelChoiceField) or field not in ('product', 'performer'):
        raise ApiProblem(400, 'invalid_query', '물품 또는 돌본 사람 선택 항목을 확인해 주세요.')
    search = request.GET.get('q', '').strip()
    if len(search) > 100:
        raise ApiProblem(400, 'invalid_query', '검색어는 100자까지 입력해 주세요.')
    limit = page_number(request.GET.get('limit', 30), maximum=100)
    page = page_number(request.GET.get('page', 1), maximum=1_000_000)
    name = 'name' if field == 'product' else 'display_name'
    query = selector.queryset.filter(**{name + '__icontains': search}).order_by(name, 'pk')
    start = (page - 1) * limit
    objects = list(query[start:start + limit + 1])
    choices = []
    for obj in objects[:limit]:
        item = {'value': str(obj.pk), 'label': getattr(obj, name)}
        if field == 'product':
            item.update(stock_item=obj.stock_item, stock_unit=obj.stock_unit, package=packaging.info(obj))
            if form.instance and str(obj.pk) == form.instance.payload.get('product_id'):
                previous_package = historical_package(form.instance.payload)
                if previous_package:
                    item['package'] = previous_package
                if form.spec.key == 'inventory' and form.original_stock_event:
                    item.update(stock_item=form.original_stock_event['name'], stock_unit=form.original_stock_event['unit'])
        choices.append(item)
    return ok({'choices': choices, 'next_page': page + 1 if len(objects) > limit else None})
