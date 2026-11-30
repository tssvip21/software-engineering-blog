"""Present existing report values without introducing statistical calculations."""
from collections import OrderedDict
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from html import escape
from math import cos, isfinite, pi, sin
from urllib.parse import urlencode

from django import template
from django.urls import reverse
from django.utils.safestring import mark_safe

from care.modules import MODULES, SELECTABLE_MODULES

register = template.Library()

TITLES = OrderedDict((
    ('weight', '체중 변화'), ('balance', '생활 균형'),
    ('pattern', '생활 패턴'), ('condition', '몸 상태'), ('care', '돌봄 변화'),
))
DESIGNS = (
    ('1', '한눈에', '큰 흐름과 다섯 가지 변화'),
    ('2', '다섯 줄', '같은 폭으로 차분하게 비교'),
    ('3', '집중', '체중과 생활에 시선을 모으기'),
    ('4', '비교', '이전과 최근을 나란히'),
    ('5', '시간', '같은 날짜 위에 기록 연결'),
    ('6', '기록판', '숫자와 실제 측정점을 분리'),
)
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


def svg_open(title, width=320, height=110):
    return [f'<svg class="integrated-svg" viewBox="0 0 {width} {height}" role="img" aria-label="{escape(str(title), quote=True)}" preserveAspectRatio="none"><title>{escape(str(title))}</title>']


def label(x, y, text, **attrs):
    options = ' '.join(f'{key.rstrip("_").replace("_", "-")}="{escape(str(value), quote=True)}"' for key, value in attrs.items())
    return f'<text x="{x:.2f}" y="{y:.2f}" {options}>{escape(str(text))}</text>'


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


def groups(points):
    result = OrderedDict()
    for point in points:
        # Units are a hard boundary: grams and minutes never share an axis.
        result.setdefault(str(point.get('unit') or ''), []).append(point)
    return result


def point_title(point):
    text = point.get('label') or display(point['value'])
    return escape(f"{stamp(point['date'])} · {point['group_label']} · {text} {point.get('unit', '')}")


def plot(points, unit, variant, key, report):
    """Only plot supplied observations; empty dates remain empty."""
    low_day, high_day = min(p['day'] for p in points), max(p['day'] for p in points)
    if variant == '5':
        low_day = min(low_day, day(report.get('previous_start')) or low_day)
        high_day = max(high_day, day(report.get('end')) or high_day)
    span = max(1, (high_day - low_day).days)
    x = lambda p: 30 + (p['day'] - low_day).days / span * 272 if high_day != low_day else 166
    clock = unit == '시각' or key == 'pattern'
    values = [p['value'] for p in points]
    floor, ceiling = (0, 1440) if clock else (min(values), max(values))
    columns = variant in ('2', '6') and key not in ('weight', 'pattern')
    if columns or key in ('condition', 'care'):
        floor = min(0, floor)
    if ceiling == floor:
        pad = max(abs(ceiling) * .05, .1 if key == 'weight' else 1)
        floor, ceiling = max(0, floor - pad), ceiling + pad
    elif not clock:
        pad = (ceiling - floor) * .12
        floor, ceiling = max(0, floor - pad), ceiling + pad
    y = lambda value: 81 - (value - floor) / (ceiling - floor) * 65
    svg = svg_open(f'{TITLES[key]} · 날짜별 실제 기록 · {unit}')
    for level in (floor, (floor + ceiling) / 2, ceiling):
        yy = y(level)
        svg.append(f'<path class="chart-gridline" d="M30 {yy:.2f}H304"/>')
    if clock:
        svg += [label(24, 84, '0시', text_anchor='end'), label(24, 51, '12', text_anchor='end'), label(24, 19, '24', text_anchor='end')]
    else:
        svg += [label(24, 84, display(floor), text_anchor='end'), label(24, 19, display(ceiling), text_anchor='end')]
    svg += [label(30, 105, low_day.strftime('%m.%d')), label(304, 105, high_day.strftime('%m.%d'), text_anchor='end')]
    group_list = list(dict.fromkeys(p['group'] for p in points))
    for index, group in enumerate(group_list):
        entries = [p for p in points if p['group'] == group]
        color = f'var(--chart-{index % 4 + 1})'
        if key == 'weight' and variant in ('1', '2', '5') and len(entries) > 1:
            # Connecting observed points is dashed across unobserved dates.
            for a, b in zip(entries, entries[1:]):
                dash = ' stroke-dasharray="3 4"' if (b['day'] - a['day']).days > 1 else ''
                svg.append(f'<path d="M{x(a):.2f} {y(a["value"]):.2f}L{x(b):.2f} {y(b["value"]):.2f}" fill="none" stroke="{color}" stroke-width="2.1"{dash}/>')
        for point in entries:
            xx, yy = x(point), y(point['value'])
            title = point_title(point)
            if columns:
                width = max(2, min(13, 238 / max(len(points), 1)))
                xx += (index - (len(group_list) - 1) / 2) * (width + 1)
                svg.append(f'<rect x="{xx-width/2:.2f}" y="{yy:.2f}" width="{width:.2f}" height="{max(1,81-yy):.2f}" rx="2" fill="{color}"><title>{title}</title></rect>')
            elif variant == '3' or key == 'care':
                svg.append(f'<path d="M{xx:.2f} 81V{yy:.2f}" stroke="{color}" opacity=".30" stroke-width="2"/>')
                svg.append(f'<circle cx="{xx:.2f}" cy="{yy:.2f}" r="3.7" fill="{color}"><title>{title}</title></circle>')
            elif variant == '6':
                svg.append(f'<rect x="{xx-3:.2f}" y="{yy-3:.2f}" width="6" height="6" rx="1.4" fill="{color}"><title>{title}</title></rect>')
            else:
                svg.append(f'<circle cx="{xx:.2f}" cy="{yy:.2f}" r="3.4" fill="{color}" stroke="var(--card-bg)" stroke-width="1.2"><title>{title}</title></circle>')
    svg.append('</svg>')
    return ''.join(svg)


def comparison_chart(comparisons, unit, variant, key):
    selected = [item for item in comparisons if str(item.get('unit') or '') == unit]
    usable = [item for item in selected if number(item.get('recent')) is not None or number(item.get('before')) is not None]
    if not usable:
        return ''
    height = max(65, len(usable) * 32 + 18)
    svg = svg_open(f'{TITLES[key]} · 이전과 최근 · {unit}', height=height)
    values = [number(item.get(side)) for item in usable for side in ('before', 'recent') if number(item.get(side)) is not None]
    largest = max(abs(value) for value in values) or 1
    for index, item in enumerate(usable):
        yy = index * 32 + 17
        name = item.get('label') or item.get('key') or ''
        if len(str(name)) > 12:
            name = str(name)[:11] + '…'
        svg.append(label(0, yy + 4, name, class_='chart-row-label'))
        svg.append(f'<path class="chart-gridline" d="M110 {yy}H308"/>')
        for side, offset, color in (('before', -4, 'var(--chart-previous)'), ('recent', 5, 'var(--chart-1)')):
            if side == 'before' and not item.get('comparable', True):
                continue
            value = number(item.get(side))
            if value is None:
                continue
            length = abs(value) / largest * 145
            period_label = '이전' if side == 'before' else '최근'
            title = escape(f"{item.get('label', '')} · {period_label} {display(value)} {unit}")
            if variant == '4':
                svg.append(f'<circle cx="{112+length:.2f}" cy="{yy+offset:.2f}" r="3.8" fill="{color}"><title>{title}</title></circle>')
            else:
                svg.append(f'<rect x="110" y="{yy+offset-3:.2f}" width="{max(1,length):.2f}" height="6" rx="3" fill="{color}"><title>{title}</title></rect>')
            svg.append(label(313, yy + offset + 3, display(value), text_anchor='end'))
    svg.append('</svg>')
    return ''.join(svg)


def clock_chart(points):
    svg = svg_open('실제로 기록한 생활 시각의 분포', height=130)
    svg.append('<circle cx="160" cy="63" r="44" class="chart-clock-ring"/>')
    for hour, x, y in ((0,160,12),(6,214,67),(12,160,123),(18,104,67)):
        svg.append(label(x,y,f'{hour}시',text_anchor='middle'))
    names = list(dict.fromkeys(p['group'] for p in points))
    for p in points:
        angle = (p['value'] % 1440) / 1440 * 2 * pi - pi/2
        group = names.index(p['group'])
        radius = 42 - (group % 3) * 10
        svg.append(f'<circle cx="{160+cos(angle)*radius:.2f}" cy="{63+sin(angle)*radius:.2f}" r="3.6" fill="var(--chart-{group%4+1})"><title>{point_title(p)}</title></circle>')
    svg.append('</svg>')
    return ''.join(svg)


def events_chart(events, title):
    known = [event for event in events if day(event.get('date'))]
    if not known:
        return ''
    dates = [day(event['date']) for event in known]
    first, last = min(dates), max(dates)
    span = max(1, (last - first).days)
    modules = list(dict.fromkeys(event.get('module') or event.get('kind') or '기록' for event in known))
    svg = svg_open(f'{title} · 실제 기록이 남은 날짜')
    svg.append('<path class="chart-gridline" d="M25 79H306"/>')
    for event in known:
        when = day(event['date'])
        xx = 27 + (when - first).days / span * 274 if first != last else 164
        category = event.get('module') or event.get('kind') or '기록'
        row = modules.index(category)
        yy = 32 + row % 3 * 19
        svg.append(f'<circle cx="{xx:.2f}" cy="{yy}" r="4" fill="var(--chart-{row%4+1})"><title>{escape(stamp(when) + " · " + str(event.get("label") or category))}</title></circle>')
    svg += [label(27, 104, first.strftime('%m.%d')), label(304, 104, last.strftime('%m.%d'), text_anchor='end'), '</svg>']
    return ''.join(svg)


def charts(card, design, report):
    points = clean_points(card)
    chart = card.get('chart') or {}
    comparisons = chart.get('comparisons') or []
    if design == '5':
        lower, upper = day(report.get('previous_start')), day(report.get('end'))
        points = [point for point in points if (lower is None or lower <= point['day']) and (upper is None or point['day'] <= upper)]
    by_unit = groups(points)
    if not points and chart.get('events'):
        rendered = events_chart(chart['events'], card['title'])
        return [{'unit': '기록 날짜', 'svg': mark_safe(rendered), 'comparison': False}] if rendered else []
    if design in ('1', '3', '4') and comparisons and card['key'] not in ('pattern', 'condition', 'care'):
        # A summary plot keeps the same unit as its headline. Other real values
        # remain in the evidence table rather than being squeezed into one plot.
        if card['key'] == 'balance':
            comparisons = [item for item in comparisons if str(item.get('unit') or '') == str(card.get('unit') or '')]
            comparisons = comparisons[:4]
        units = list(dict.fromkeys(str(item.get('unit') or '') for item in comparisons))
        output = []
        for unit in units:
            rendered = comparison_chart(comparisons, unit, design, card['key'])
            if rendered:
                output.append({'unit': unit, 'svg': mark_safe(rendered), 'comparison': True})
        if output and (card['key'] != 'weight' or design == '4'):
            return output
    if design == '3' and card['key'] == 'pattern' and points:
        return [{'unit': '기록 시각', 'svg': mark_safe(clock_chart(points)), 'comparison': False}]
    return [{'unit': unit, 'svg': mark_safe(plot(values, unit, design, card['key'], report)), 'comparison': False} for unit, values in by_unit.items()]


@register.simple_tag
def integrated_board(report, design='1'):
    design = str(design)
    if design not in {value[0] for value in DESIGNS}:
        design = '1'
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
        card['charts'] = charts(card, design, report)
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
        primary_label = str(chart.get('label') or '')
        if key == 'weight':
            card['value_caption'] = stamp(card.get('measurement_date')) + ' 실측' if card.get('measurement_date') else '직접 측정'
            if card.get('coverage', {}).get('stale'):
                card['value_caption'] += ' · 이전 기록'
        elif key == 'balance':
            card['value_caption'] = '활동 · 기록일 평균' if primary_label == '겹침을 뺀 활동 시간' else primary_label + ' · 기록일 평균'
        elif key == 'pattern':
            card['value_caption'] = primary_label.replace('먹이·급여', '급여')
        elif key == 'condition':
            card['value_caption'] = '평소와 다른 관찰' if card.get('unit') == '일' else '메모·관찰 기록'
        else:
            card['value_caption'] = '실제 돌봄 이력'
        source_urls = {item.get('id'): item.get('url') for item in card.get('evidence') or []}
        card['events'] = [{**event, 'url': next((source_urls.get(ident) for ident in event.get('ids') or [] if source_urls.get(ident)), '')}
                          for event in chart.get('events') or []]
        card['is_long'] = len(str(card['value'])) > 9
        card['is_short'] = len(str(card['value'])) <= 6
        card['has_chart'] = bool(card['charts'])
        legend = OrderedDict((p['group'], p['group_label']) for p in card['points'])
        card['legend'] = [{'label': name, 'index': index % 4 + 1} for index, name in enumerate(legend.values())]
        card['state_label'] = {'ready': '기록 확인', 'partial': '일부 기록', 'insufficient': '자료 부족', 'unchanged': '비슷한 흐름'}.get(card['state'], '기록 확인')
        cards.append(card)
    return {'design': design, 'cards': cards, 'advice': integrated.get('advice') or [],
            'has_data': any(card.get('has_data') for card in cards),
            'name': next(item[1] for item in DESIGNS if item[0] == design)}


@register.simple_tag
def integrated_designs(report, current='1'):
    base = {'days': report.get('days', 7)}
    if report.get('end'):
        base['end'] = report['end'].isoformat() if hasattr(report['end'], 'isoformat') else report['end']
    return [{'id': key, 'name': name, 'description': description,
             'url': '?' + urlencode({**base, 'design': key}), 'selected': str(current) == key}
            for key, name, description in DESIGNS]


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
