"""Printable, permission-scoped observations from one pet's records."""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from django import forms
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_GET

from care import services
from care.inventory.supplies import visible_records
from care.models import Activity
from care.modules import MODULES, SENSITIVE_KEYS, payload_display
from care.modules import signed_stat_text as signed
from care.reporting.display_values import duration, plain
from care.reporting.history import possible_older_interval
from care.reporting.integrated import actual_time, source
from care.reporting.module_reports import eligible, weight_kg
from care.reporting.observations import completed_interval, walk_distance_km
from care.reporting.stats import bounds
from care.services.record_visibility import prepare_routine_versions, shared_record

MAX_RECORDS = 500
MAX_DAYS = 366
DEFAULT_MODULES = ('weight', 'meal', 'treat', 'drink', 'toilet', 'walk', 'play', 'sleep')


class ReportForm(forms.Form):
    start = forms.DateField(label='시작일', widget=forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'))
    end = forms.DateField(label='종료일', widget=forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'))
    modules = forms.MultipleChoiceField(label='보고서에 넣을 활동', widget=forms.CheckboxSelectMultiple)
    notes = forms.BooleanField(label='기록에 직접 적은 메모 포함', required=False)

    def __init__(self, data, *, member, today):
        allowed = services.visible_modules(member)
        super().__init__(data, initial={'start': today - timedelta(days=6), 'end': today,
                                       'modules': [key for key in DEFAULT_MODULES if key in allowed]})
        self.fields['modules'].choices = [(key, MODULES[key].name + (' (민감 항목)' if key in SENSITIVE_KEYS else ''))
                                          for key in allowed]
        for name in ('start', 'end'):
            self.fields[name].widget.attrs.update(min='0001-01-04', max='9999-12-30')

    def clean(self):
        values = super().clean()
        start, end = values.get('start'), values.get('end')
        if start and end:
            if start < date(1, 1, 4) or end >= date.max or not 0 <= (end - start).days < MAX_DAYS:
                raise forms.ValidationError(f'종료일이 시작일과 같거나 뒤인 {MAX_DAYS}일 이내의 기간을 골라 주세요.')
        return values


def report_rows(member, choices, now):
    start, end, modules = (choices[key] for key in ('start', 'end', 'modules'))
    lower, upper = bounds(member.room, start, end)
    window = Q(occurred_at__gte=lower)
    interval_modules = {'sleep', 'walk', 'play', 'training'}.intersection(modules)
    if interval_modules:
        prior = Q(module__in=interval_modules, status='done', occurred_at__lt=lower)
        window |= prior & (Q(ended_at__gt=lower) | (
            Q(ended_at__isnull=True, payload__has_key='minutes') & possible_older_interval(lower)))
    query = Activity.objects.filter(window, room_id=member.room_id, voided=False, module__in=modules,
                                    occurred_at__lt=upper)
    if 'inventory' in modules:
        query = visible_records(member, query)
    rows = []
    lower_ts, upper_ts = lower.timestamp(), upper.timestamp()
    intervals = {}
    for index, row in enumerate(query.order_by('occurred_at', 'created_at', 'pk').iterator(chunk_size=128)):
        if index >= 5000:
            raise forms.ValidationError('확인할 과거 구간 기록이 많아요. 기간이나 활동을 나누어 주세요.')
        interval = None
        if row.module in interval_modules and row.status == 'done' and isinstance(row.payload, dict):
            if isinstance(row.payload.get('_provenance', {}), dict) and source(row) != 'automatic':
                interval = completed_interval(row, now)
        if interval and interval[1] > lower_ts and interval[0] < upper_ts:
            intervals[row.pk] = interval
        elif row.occurred_at < lower:
            continue
        rows.append(row)
        if len(rows) > MAX_RECORDS:
            raise forms.ValidationError(f'선택한 기록이 {MAX_RECORDS}건을 넘어요. 기간이나 활동을 줄여 다시 만들어 주세요.')
    versions = prepare_routine_versions(member, ((row.module, row.payload) for row in rows))
    rows = [shared_record(member, row, versions=versions) for row in rows]
    zone = ZoneInfo(member.room.timezone)
    weights = [(row, kg) for row in eligible(rows, member.room_id, {'weight'}, now)
               if actual_time(row, zone) and (kg := weight_kg(row)) is not None]
    weights = weights[-2:]
    changes = signed(weights[1][1] - weights[0][1]) if len(weights) == 2 else None
    observations = []
    for row in rows:
        payload = row.payload
        provenance = payload.get('_provenance') or {}
        if source(row) == 'automatic':
            status = '자동 기록 · 확인 전'
        elif row.status == 'planned' or payload.get('_entry_kind') == 'schedule':
            status = '예정'
        elif provenance.get('source') == 'confirmed':
            status = '자동 기록 · 직접 확인됨'
        else:
            status = row.get_status_display()
        # Keep form values, dropping UI metadata such as private preset and supply names.
        inputs = {field.key: payload[field.key] for field in MODULES[row.module].fields if field.key in payload}
        fields = payload_display(row.module, inputs, status=row.status)
        if row.pk in intervals:
            begin, finish = intervals[row.pk]
            if begin < lower_ts or finish > upper_ts:
                seconds = min(finish, upper_ts) - max(begin, lower_ts)
                fields.append(('선택 기간 안의 시간', duration(seconds, '초').text))
                fields.append(('실제 종료 시각', datetime.fromtimestamp(finish, zone).strftime('%Y.%m.%d %H:%M %z')))
        if row.module == 'walk' and inputs.get('distance') is not None and walk_distance_km(row) is None:
            fields = [('일부 구간 거리 · 전체 거리 미확인' if label == '산책 거리' else label, value)
                      for label, value in fields]
        if row.module in ('meal', 'treat') and payload.get('consumed') in (None, ''):
            fields.append(('실제로 먹은 양', '미기록'))
        observations.append({'pk': row.pk, 'when': row.occurred_at, 'module': MODULES[row.module].name,
                             'status': status, 'scheduled': not actual_time(row, zone) or row.status == 'planned',
                             'fields': fields, 'note': row.note if choices.get('notes') else ''})
    return {'rows': observations, 'weights': [(row.occurred_at, plain(kg)) for row, kg in weights],
            'weight_selected': 'weight' in modules, 'weight_change': changes, 'now': now, 'start': start, 'end': end}


@require_GET
def vet_report(request, room_id):
    room, member = services.get_room(request, room_id)
    if settings.PUBLIC_DEMO or not request.user.is_authenticated:
        raise PermissionDenied('진료 참고 보고서를 만들려면 로그인해 주세요.')
    now = timezone.now()
    form = ReportForm(request.GET if 'preview' in request.GET else None, member=member,
                      today=now.astimezone(ZoneInfo(room.timezone)).date())
    editing = request.GET.get("edit") == "1"
    if form.is_bound and form.is_valid() and not editing:
        try:
            data = report_rows(member, form.cleaned_data, now)
        except forms.ValidationError as error:
            form.add_error(None, error)
        else:
            return render(request, 'care/statistics/vet_print.html', data | {'form': form, 'room': room, 'member': member})
    return render(request, 'care/statistics/vet_report.html', {'form': form, 'room': room, 'member': member,
                  'title': '진료 참고 보고서', 'active_tab': 'overview'}, status=400 if form.is_bound and form.errors else 200)
