"""Present existing report values without introducing statistical calculations."""
from collections import OrderedDict
from datetime import date, datetime
from decimal import InvalidOperation
from math import isfinite
from urllib.parse import urlencode

from django import template
from django.urls import reverse

from care.modules import MODULES, SELECTABLE_MODULES

register = template.Library()

TITLES = OrderedDict((
    ('weight', '체중 변화'), ('balance', '생활 균형'),
    ('pattern', '생활 패턴'), ('condition', '몸 상태'), ('care', '돌봄 변화'),
))
GROUP_NAMES = {key: value.name for key, value in MODULES.items()}
GROUP_NAMES.update({'observations': '관찰된 변화', 'care': '실제 돌봄', 'weight': '체중'})


def number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
        return result if isfinite(result) else None
    except (ValueError, TypeError, InvalidOperation):
        return None


def display(value):
    result = number(value)
    if result is None:
        return '—'
    return f'{result:,.2f}'.rstrip('0').rstrip('.') if result % 1 else f'{result:,.0f}'


def day(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except (ValueError, TypeError):
        return None


def stamp(value):
    parsed = day(value)
    return parsed.strftime('%m.%d') if parsed else str(value or '')


def display_text(value):
    if isinstance(value, dict):
        return value.get('text') or ''
    return getattr(value, 'text', '') if value is not None else ''


def clean_points(card):
    chart = card.get('chart') or {}
    names = {item.get('key'): item.get('label') for item in chart.get('comparisons') or []}
    result = []
    for raw in chart.get('points') or card.get('series') or []:
        value = number(raw.get('value'))
        observed = day(raw.get('date'))
        if value is None or observed is None:
            continue
        point = dict(raw)
        point.update(value=value, day=observed, date=observed.isoformat(),
                     unit=raw.get('unit') or chart.get('unit') or card.get('unit') or '',
                     group=str(raw.get('group') or card.get('key') or 'records'))
        point['group_label'] = names.get(point['group']) or GROUP_NAMES.get(point['group']) or chart.get('label') or '기록값'
        result.append(point)
    return sorted(result, key=lambda point: (point['date'], point['group']))


@register.simple_tag
def integrated_board(report):
    """Prepare the five cards for the expandable evidence section."""
    integrated = report.get('integrated') or {}
    source = {card.get('key'): card for card in integrated.get('cards') or []}
    cards = []
    for key, title in TITLES.items():
        raw = source.get(key, {})
        card = dict(raw)
        card.update(key=key, title=title, value=raw.get('value') or '—',
                    unit=raw.get('unit') or '', state=raw.get('state') or 'insufficient',
                    summary=raw.get('summary') or '이 기간에 확인할 기록이 없어요.',
                    change=raw.get('change') or raw.get('comparison') or '')
        card['points'] = clean_points(card)
        chart = dict(card.get('chart') or {})
        comparison_rows = []
        for item in chart.get('comparisons') or []:
            copied = dict(item)
            for side in ('before', 'recent'):
                value = number(item.get(side))
                if value is not None and item.get('unit') == '시각':
                    minute = round(value) % 1440
                    copied[side + '_text'] = f'{minute // 60:02d}:{minute % 60:02d}'
                else:
                    copied[side + '_text'] = display(value)
            comparison_rows.append(copied)
        chart['comparisons'] = comparison_rows
        card['chart'] = chart
        source_urls = {item.get('id'): item.get('url') for item in card.get('evidence') or []}
        card['events'] = [{**event, 'url': next((source_urls.get(ident) for ident in event.get('ids') or [] if source_urls.get(ident)), '')}
                          for event in chart.get('events') or []]
        card['state_label'] = {'ready': '기록 확인', 'partial': '일부 기록', 'insufficient': '자료 부족', 'unchanged': '비슷한 흐름'}.get(card['state'], '기록 확인')
        cards.append(card)
    return {'cards': cards}


@register.simple_tag
def integrated_module_details(report, room):
    enabled = set(report.get('enabled') or [])
    metrics = {item['key']: item for item in report.get('module_cards') or []}
    counts = {item['module']: item for item in report.get('counts') or []}
    result = []
    for key in SELECTABLE_MODULES:
        if key not in enabled or key not in MODULES:
            continue
        spec = MODULES[key]
        card, count = metrics.get(key), counts.get(key)
        date_query = {'start': str(report.get('start') or ''), 'end': str(report.get('end') or '')}
        entry = {'key': key, 'name': spec.name, 'icon': spec.icon, 'comparison': card, 'count': count,
                 'url': reverse('statistics', args=[room.pk, key]) + '?' + urlencode(date_query),
                 'records_url': (count or {}).get('url') or reverse('records', args=[room.pk]) + '?' + urlencode({**date_query, 'modules': key, 'state': 'done'}),
                 'headline': '기록 없음', 'caption': '최근 기간'}
        if card:
            usable = [metric for metric in card.get('metrics') or [] if metric.get('recent', {}).get('value') is not None]
            if usable:
                recent = usable[0]['recent']
                entry.update(headline=display_text(recent.get('display')) or recent.get('text') or '—',
                             caption=usable[0].get('name') or '최근 기록')
        if count and (count.get('recent') or not card):
            entry.update(headline=f"{count.get('recent', 0)}건", caption=count.get('name') or '남긴 기록')
        if key == 'weight' and report.get('latest_weight'):
            entry.update(headline=f"{report['latest_weight'].get('text', '—')} kg", caption='마지막 실제 측정')
        if key == 'inventory':
            entry.update(items=report.get('inventory', {}).get('items') or [],
                         headline=f"{len(report.get('inventory', {}).get('items') or [])}품목", caption='기록된 물품')
        if key == 'expense':
            entry['expenses'] = report.get('expenses') or []
            if entry['expenses']:
                entry['headline'] = display_text(entry['expenses'][0].get('recent_display')) or '—'
                entry['caption'] = '통화별 지출'
        if key == 'training':
            entry['training_rates'] = report.get('training_rates') or []
        if key == 'observation':
            entry['notes'] = report.get('notes') or []
        result.append(entry)
    return result
