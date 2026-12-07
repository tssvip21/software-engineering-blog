"""Present existing report values without introducing statistical calculations."""
from collections import OrderedDict

from django import template

from care.modules import MODULES
from care.presentation.evidence import evidence_view
from care.reporting.overview_charts import day, display, number
from care.reporting.statistics_data import integrated_module_details

register = template.Library()

TITLES = OrderedDict((
    ('weight', '체중 변화'), ('balance', '식사·활동'),
    ('pattern', '생활 패턴'), ('condition', '몸 상태'), ('care', '병원·관리 이력'),
))
GROUP_NAMES = {key: value.name for key, value in MODULES.items()}
GROUP_NAMES.update({'observations': '상태 변화', 'care': '관리 기록', 'weight': '체중'})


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
        card['simple'] = evidence_view(card, report)
        cards.append(card)
    return {'cards': cards}


register.simple_tag(integrated_module_details)
