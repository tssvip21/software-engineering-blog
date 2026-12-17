"""Plain-language view of one evidence card.

Only rewords and regroups values the report already computed; no new statistics.
"""
import re

from care.reporting.overview_charts import day, number

STATE_CHIPS = {
    'ready': '기록 충분', 'unchanged': '비슷해요',
    'partial': '일부 기록', 'insufficient': '기록 부족',
}
DIRECTION_WORDS = {
    'increase': '늘었어요', 'decrease': '줄었어요', 'unchanged': '비슷해요',
    'later': '늦어졌어요', 'earlier': '빨라졌어요',
}
# Ordered: longer phrases first so shorter ones do not split them.
LABEL_WORDS = (
    (' 첫 기록', ' 첫 기록 시각'),
    (' 증가', ' 늘어남'),
    (' 감소', ' 줄어듦'),
)
PENDING_WORDS = {
    '하루에 두 번 이상 밥 준 시각을 남기면 볼 수 있어요.': '하루에 두 번 이상 밥 준 시각을 남기면 볼 수 있어요.',
}
SUMMARY_WORDS = (
    (' 첫 기록 시각', ' 시각'),
    (' 증가', ' 늘어남'),
    (' 감소', ' 줄어듦'),
)


def plain_label(text):
    text = str(text or '')
    for old, new in LABEL_WORDS:
        text = text.replace(old, new)
    return text


def plain_summary(text):
    text = str(text or '')
    for old, new in SUMMARY_WORDS:
        text = text.replace(old, new)
    return text


def korean_date(value):
    observed = day(value)
    return f'{observed.month}월 {observed.day}일' if observed else ''


def particle(word):
    """Return 이 or 가 for the last Hangul syllable of word."""
    last = str(word).rstrip()[-1:]
    return '이' if last and '가' <= last <= '힣' and (ord(last) - 0xAC00) % 28 else '가'


def amount(value, unit):
    """Round for reading: kg keeps two decimals, everything else whole numbers."""
    n = number(value)
    if n is None:
        return '—'
    if unit == 'kg' or unit == 'pH':
        text = f'{n:.2f}'.rstrip('0').rstrip('.')
    elif abs(n) < 10 and n % 1:
        text = f'{n:.1f}'.rstrip('0').rstrip('.')
    else:
        text = f'{n:,.0f}'
    return with_unit(text, unit)


def with_unit(text, unit):
    if text in ('', '—', None):
        return '—'
    if unit in ('', '시각', None):
        return str(text)
    return f'{text} {unit}' if unit == 'pH' else f'{text}{unit}'


def span_days(start, end):
    lo, hi = day(start), day(end)
    return (hi - lo).days + 1 if lo and hi and hi >= lo else None


def weight_change(before, recent):
    if before is None or recent is None:
        return '아직 한 번만 쟀어요'
    delta = round(recent - before, 3)
    if delta == 0:
        return '지난 측정과 같아요'
    grams = abs(delta) * 1000
    size = f'{grams:,.0f}g' if grams < 1000 else f'{abs(delta):.2f}'.rstrip('0').rstrip('.') + 'kg'
    return f'지난 측정보다 {size} ' + ('늘었어요' if delta > 0 else '줄었어요')


CHANGE_PIECE = re.compile(r'^(.+?) (늘어남|줄어듦|늦어짐|빨라짐)$')
PIECE_VERBS = {'늘어남': '늘었어요', '줄어듦': '줄었어요', '늦어짐': '늦어졌어요', '빨라짐': '빨라졌어요'}


def sentence(text):
    """Turn "A 늘어남 · B 줄어듦." lists and MM.DD dates into short sentences."""
    text = re.sub(r'\b(\d{2})\.(\d{2})\b', lambda m: f'{int(m[1])}월 {int(m[2])}일', text)
    out = []
    for part in re.split(r'(?<=[.])\s+', text.strip()):
        pieces = [p.strip() for p in part.rstrip('.').split(' · ')]
        matched = [CHANGE_PIECE.match(p) for p in pieces]
        if pieces and all(matched):
            out += [f'{m[1]}{particle(m[1])} {PIECE_VERBS[m[2]]}.' for m in matched]
        else:
            out.append(part)
    return ' '.join(out)


QUESTION_TITLES = {'weight': '체중 변화', 'balance': '식사·활동', 'pattern': '생활 패턴',
                   'condition': '몸 상태', 'care': '병원·관리 이력'}
BIG_LABELS = {'condition': '평소와 다른 날', 'care': '주요 이력'}
ROW_LIMIT = 5




def evidence_view(card, report, shown, record_count):
    """Build the fields the simple evidence template reads."""
    key = card.get('key')
    days = span_days(report.get('start'), report.get('end'))
    current_name = report.get('current_name') or (f'최근 {days}일' if days else '최근')
    previous_name = report.get('previous_name') or (f'그 전 {days}일' if days else '이전')
    coverage = card.get('coverage') or {}
    chart = card.get('chart') or {}
    findings = {item.get('key'): item.get('change') for item in card.get('findings') or []}
    event = card.get('event') if key == 'care' else None
    view = {'title': QUESTION_TITLES.get(key, card.get('title')), 'chip': STATE_CHIPS.get(card.get('state'), '기록 부족'), 'context': [], 'score': '', 'notes': [],
            'happenings': [], 'tip': '', 'period': '', 'median': '', 'notes_visible': [], 'context_title': ''}

    if event:
        span = event.get('window_days') or 0
        view['columns'] = (f'전 {span}일', f'후 {span}일')
    elif key == 'weight':
        view['columns'] = ('지난 측정', '이번 측정')
    else:
        view['columns'] = (previous_name, current_name)
        ranges = [(report.get('previous_start'), report.get('previous_end')), (report.get('start'), report.get('end'))]


    rows = []
    for item in chart.get('comparisons') or []:
        unit = item.get('unit') or ''
        direction = findings.get(item.get('key')) if item.get('comparable') else None
        words = DIRECTION_WORDS.get(direction, '')
        if unit == '°C' and direction in ('increase', 'decrease'):
            words = '올랐어요' if direction == 'increase' else '내려갔어요'
        if not item.get('comparable'):
            words = ('비교할 기록이 부족해요' if item.get('before') is None or item.get('recent') is None else
                     '기록한 날이 적어요' if item.get('reason') == '기록한 날이 적어요' else '기록 방식이 달라요')
        rows.append({'label': plain_label(item.get('label')),
                     'before': item.get('before_text') if unit == '시각' else amount(item.get('before'), unit),
                     'recent': item.get('recent_text') if unit == '시각' else amount(item.get('recent'), unit),
                     'change': words, 'moved': direction not in (None, 'unchanged', 'insufficient')})
    if event and rows:
        view['period'] = f'{korean_date(event.get("date"))} 전후 비교'

    unit = '' if card.get('unit') in ('시각', None) else card.get('unit')
    raw = card.get('raw_value')
    view['big'] = (amount(raw, unit) if raw is not None and unit else with_unit(card.get('value'), unit)) if card.get('value') not in (None, '—') else ''
    view['big_label'] = BIG_LABELS.get(key) or ('' if key == 'weight' else plain_label(chart.get('label')))
    view['say'] = sentence(plain_summary(card.get('summary')))

    if key == 'weight':
        view['big_label'] = ''
        comparison = next(iter(chart.get('comparisons') or []), None)
        if comparison:
            view['say'] = weight_change(number(comparison.get('before')) if comparison.get('comparable') else None,
                                        number(comparison.get('recent')))
            measured = [p for p in card.get('points') or [] if p.get('group') == 'weight']
            if len(measured) >= 2 and comparison.get('comparable'):
                rows.insert(0, {'label': '측정일', 'before': korean_date(measured[-2]['date']),
                                'recent': korean_date(measured[-1]['date']), 'change': '', 'moved': False})
        for row in rows:
            row['change'] = ''
        for item in card.get('breakdown') or []:
            label = str(item.get('label') or '')
            if item.get('state') == 'observed':
                view['score'] = f'체형 점수(BCS) 9점 중 {item.get("value")}점 · {korean_date(str(item.get("change"))[:10])}'
            elif label.startswith('지난 측정 이후 '):
                name = plain_label(label.replace('지난 측정 이후 ', ''))
                view['context'].append({'label': name, 'value': amount(item.get('value'), item.get('unit'))})
        if view['context']:
            view['context_title'] = '지난 측정 이후'
        period = (card.get('weight_benchmarks') or {}).get('period') or {}
        measured_days = period.get('measurement_days')
        if measured_days is not None and days:
            if measured_days == 0:
                view['tip'] = f'{current_name} 동안 체중 기록이 없어요.'
            elif measured_days == 1:
                view['tip'] = f'{current_name} 동안 체중을 하루만 쟀어요. 자주 잴수록 추이를 정확히 볼 수 있어요.'
            else:
                view['median'] = f'{current_name} 체중 중앙값 {period.get("median_text")}kg'
    # Changed rows first, then the rest in their original order; long tables fold.
    rows.sort(key=lambda row: not row['moved'])
    view['rows'], view['more_rows'] = rows[:ROW_LIMIT], rows[ROW_LIMIT:]
    from care.reporting.daily_grid import card_grid
    view['grid'] = card_grid(report.get('daily_grid'), key, report)
    if key != 'weight':
        for item in card.get('breakdown') or []:
            if item.get('value') == '보류':
                reason = PENDING_WORDS.get(item.get('change'), item.get('change'))
                view['notes_visible'].append(f'{plain_label(item.get("label"))}: {reason}')

    for event_item in card.get('events') or []:
        view['happenings'].append({'date': korean_date(event_item.get('date')), 'label': event_item.get('label'),
                                   'url': event_item.get('url') or ''})

    shown_ids = {item.get('id') for item in shown}
    values = {}
    for point in card.get('points') or []:
        ids = shown_ids.intersection(point.get('ids') or ())
        if ids:
            unit = point.get('unit') or ''
            value = point.get('label') if unit == '시각' else amount(point.get('value'), unit)
            values.update(dict.fromkeys(ids, value))
    view['records'] = [{'date': korean_date(item.get('date')),
                        'label': item.get('label'), 'value': values.get(item.get('id'), ''),
                        'automatic': item.get('source') == 'automatic', 'url': item.get('url')}
                       for item in shown]
    view['record_count'] = record_count
    view['more_records'] = record_count - len(shown)
    if coverage.get('automatic_records'):
        view['notes'].append(f'자동으로 남은 기록 {coverage["automatic_records"]}건은 따로 셌어요.')
    return view
