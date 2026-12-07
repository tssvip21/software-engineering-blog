"""Plain-language view of one evidence card.

Only rewords and regroups values the report already computed; no new statistics.
"""
import re

from care.reporting.overview_charts import day, number

STATE_CHIPS = {
    'ready': '기록 충분', 'unchanged': '비슷해요',
    'partial': '기록 조금 부족', 'insufficient': '기록 부족',
}
DIRECTION_WORDS = {
    'increase': '늘었어요', 'decrease': '줄었어요', 'unchanged': '비슷해요',
    'later': '늦어졌어요', 'earlier': '빨라졌어요',
}
# Ordered: longer phrases first so shorter ones do not split them.
LABEL_WORDS = (
    ('같은 급여의 제공량', '한 번에 준 양'),
    ('같은 급여의 확인 섭취', '한 번에 먹은 양'),
    ('같은 급여의 남긴 양', '한 번에 남긴 양'),
    ('같은 날 기록된 급여 간격', '밥 주는 간격'),
    ('겹침을 뺀 활동 시간', '움직인 시간'),
    ('직접 관찰한 수면·휴식', '잠·휴식 시간'),
    ('직접 측정한 음수', '마신 물'),
    ('변화 관찰일 비율', '평소와 다른 날 비율'),
    ('관심 적음 비율 · ', '관심 적은 비율 · '),
    ('훈련 성공/시도 · ', '훈련 성공 비율 · '),
    ('주식·간식 확인 섭취', '먹이 전체 먹은 양'),
    ('주식·간식 제공', '먹이 전체 준 양'),
    ('확인 섭취', '먹은 양'),
    ('자동 설정 ', '자동 '),
    (' 첫 기록', ' 처음 기록한 시각'),
    ('실측 체중', '몸무게'),
)
PENDING_WORDS = {
    '하루 두 번 이상의 실제 급여 시각이 필요해요': '하루에 두 번 이상 밥 준 시각을 남기면 볼 수 있어요.',
}
SUMMARY_WORDS = (
    ('비교 가능한 기록의 양은 이전과 같아요.', '기록한 양이 그 전과 비슷해요.'),
    ('한쪽 기간의 자료가 없거나 기록 종류가 달라 변화를 비교하지 않았어요.', '한쪽 기간의 기록이 없어서 아직 비교할 수 없어요.'),
    ('제공량이나 실제 활동 시간이 기록되면 서로의 변화를 함께 볼 수 있어요.', '밥 준 양이나 움직인 시간을 남기면 볼 수 있어요.'),
    ('기록된 주식·간식의 총량은 같고, 제공 또는 확인 섭취의 구성이 바뀌었어요.', '먹은 총량은 같지만 밥과 간식의 비율이 바뀌었어요.'),
    ('기록된 전체 활동 시간은 같고, 활동 종류의 구성이 바뀌었어요.', '움직인 시간은 같지만 활동 종류가 바뀌었어요.'),
    ('비교 가능한 첫 기록의 시간대는 같아요.', '처음 기록한 시각이 그 전과 비슷해요.'),
    ('시각이 적힌 첫 기록을 기준으로 해요.', '시각을 함께 남기면 하루 흐름을 볼 수 있어요.'),
    (' 첫 기록 시각이 더 들쭉날쭉해졌어요.', ' 시각이 들쭉날쭉해졌어요.'),
    (' 첫 기록 시각의 편차가 줄었어요.', ' 시각이 더 일정해졌어요.'),
    (' 첫 기록 시각', ' 시각'),
    (' 증가', ' 늘어남'),
    (' 감소', ' 줄어듦'),
)


def plain_label(text):
    text = str(text or '')
    for old, new in LABEL_WORDS:
        text = text.replace(old, new)
    for old, new in (('제공량', '준 양'), (' 제공', ' 준 양')):
        text = text.replace(old, new)
    return text


def plain_summary(text):
    text = str(text or '')
    for old, new in SUMMARY_WORDS:
        text = text.replace(old, new)
    return plain_label(text)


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
        return '지난번과 같아요'
    grams = abs(delta) * 1000
    size = f'{grams:,.0f}g' if grams < 1000 else f'{abs(delta):.2f}'.rstrip('0').rstrip('.') + 'kg'
    return f'지난번보다 {size} ' + ('늘었어요' if delta > 0 else '줄었어요')


CHANGE_PIECE = re.compile(r'^(.+?) (늘어남|줄어듦|늦어짐|빨라짐)$')
PIECE_VERBS = {'늘어남': '늘었어요', '줄어듦': '줄었어요', '늦어짐': '늦어졌어요', '빨라짐': '빨라졌어요'}


def sentence(text):
    """Turn "A 늘어남 · B 줄어듦." lists and MM.DD dates into short sentences."""
    text = re.sub(r'\b(\d{2})\.(\d{2})\b', lambda m: f'{int(m[1])}월 {int(m[2])}일', text)
    text = text.replace('돌봄 전후', '돌봄 앞뒤').replace('전후 기록', '앞뒤 기록')
    out = []
    for part in re.split(r'(?<=[.])\s+', text.strip()):
        pieces = [p.strip() for p in part.rstrip('.').split(' · ')]
        matched = [CHANGE_PIECE.match(p) for p in pieces]
        if pieces and all(matched):
            out += [f'{m[1]}{particle(m[1])} {PIECE_VERBS[m[2]]}.' for m in matched]
        else:
            out.append(part)
    return ' '.join(out)


QUESTION_TITLES = {'weight': '몸무게가 변했어요?', 'balance': '잘 먹고 놀았어요?', 'pattern': '하루 일과가 일정해요?',
                   'condition': '평소와 달랐어요?', 'care': '어떤 돌봄을 했어요?'}
BIG_LABELS = {'condition': '평소와 다른 날', 'care': '돌봄 기록'}
ROW_LIMIT = 5


def evidence_view(card, report):
    """Build the fields the simple evidence template reads."""
    key = card.get('key')
    days = span_days(report.get('start'), report.get('end'))
    coverage = card.get('coverage') or {}
    chart = card.get('chart') or {}
    findings = {item.get('key'): item.get('change') for item in card.get('findings') or []}
    event = card.get('event') if key == 'care' else None
    view = {'title': QUESTION_TITLES.get(key, card.get('title')), 'chip': STATE_CHIPS.get(card.get('state'), '기록 부족'), 'context': [], 'score': '', 'notes': [],
            'happenings': [], 'tip': '', 'period': '', 'median': '', 'notes_visible': [], 'context_title': ''}

    if event:
        span = event.get('window_days') or 0
        view['columns'] = (f'돌봄 전 {span}일', f'돌봄 뒤 {span}일')
    elif key == 'weight':
        view['columns'] = ('지난번', '이번')
    else:
        view['columns'] = (f'그 전 {days}일', f'최근 {days}일') if days else ('그 전', '최근')

    rows = []
    for item in chart.get('comparisons') or []:
        unit = item.get('unit') or ''
        direction = findings.get(item.get('key')) if item.get('comparable') else None
        words = DIRECTION_WORDS.get(direction, '')
        if unit == '°C' and direction in ('increase', 'decrease'):
            words = '올랐어요' if direction == 'increase' else '내려갔어요'
        if not item.get('comparable'):
            words = '비교할 기록이 부족해요' if item.get('before') is None or item.get('recent') is None else '기록 방식이 달라요'
        rows.append({'label': plain_label(item.get('label')),
                     'before': item.get('before_text') if unit == '시각' else amount(item.get('before'), unit),
                     'recent': item.get('recent_text') if unit == '시각' else amount(item.get('recent'), unit),
                     'change': words, 'moved': direction not in (None, 'unchanged', 'insufficient')})
    if event and rows:
        view['period'] = f'{korean_date(event.get("date"))} 돌봄 앞뒤로 비교했어요.'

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
                rows.insert(0, {'label': '잰 날', 'before': korean_date(measured[-2]['date']),
                                'recent': korean_date(measured[-1]['date']), 'change': '', 'moved': False})
        for row in rows:
            row['change'] = ''
        for item in card.get('breakdown') or []:
            label = str(item.get('label') or '')
            if item.get('state') == 'observed':
                view['score'] = f'몸매 점수 9점 중 {item.get("value")}점 · {korean_date(str(item.get("change"))[:10])}'
            elif label.startswith('두 측정 사이 '):
                name = plain_label(label.replace('두 측정 사이 ', '').replace('겹침을 뺀 활동', '움직인 시간'))
                view['context'].append(f'{name} {amount(item.get("value"), item.get("unit"))}')
        if view['context']:
            view['context_title'] = '지난번에 잰 뒤'
        period = (card.get('weight_benchmarks') or {}).get('period') or {}
        measured_days = period.get('measurement_days')
        if measured_days is not None and days:
            if measured_days == 0:
                view['tip'] = f'최근 {days}일 동안 몸무게를 재지 않았어요.'
            elif measured_days == 1:
                view['tip'] = f'최근 {days}일 동안 몸무게를 하루만 쟀어요. 자주 잴수록 더 정확해져요.'
            else:
                view['median'] = f'최근 {days}일 평소 몸무게 {period.get("median_text")}kg (잰 날들의 가운데 값)'
    elif card.get('has_data') and not event and days:
        observed, compared = coverage.get('observed_days') or 0, coverage.get('comparison_days') or 0
        if observed <= 1:
            view['tip'] = f'최근 {days}일 중 {observed}일만 기록이 있어요. 자주 남길수록 더 정확해져요.'
        elif compared == 0:
            view['tip'] = '그 전 기간 기록이 없어서 아직 비교할 수 없어요.'
    # Changed rows first, then the rest in their original order; long tables fold.
    rows.sort(key=lambda row: not row['moved'])
    view['rows'], view['more_rows'] = rows[:ROW_LIMIT], rows[ROW_LIMIT:]
    if key != 'weight':
        for item in card.get('breakdown') or []:
            if item.get('value') == '보류':
                reason = PENDING_WORDS.get(item.get('change'), item.get('change'))
                view['notes_visible'].append(f'{plain_label(item.get("label"))}: {reason}')

    for event_item in card.get('events') or []:
        view['happenings'].append({'date': korean_date(event_item.get('date')), 'label': event_item.get('label'),
                                   'url': event_item.get('url') or ''})

    values = {}
    for point in card.get('points') or []:
        for ident in point.get('ids') or []:
            unit = point.get('unit') or ''
            values[ident] = point.get('label') if unit == '시각' else amount(point.get('value'), unit)
    records = [{'date': korean_date(item.get('date')), 'sort': str(item.get('date') or ''),
                'label': item.get('label'), 'value': values.get(item.get('id'), ''),
                'automatic': item.get('source') == 'automatic', 'url': item.get('url')}
               for item in card.get('evidence') or []]
    records.sort(key=lambda r: r['sort'], reverse=True)
    view['records'] = records[:12]
    view['record_count'] = len(records)
    view['more_records'] = max(0, len(records) - 12)
    if coverage.get('automatic_records'):
        view['notes'].append(f'자동으로 남은 기록 {coverage["automatic_records"]}건은 따로 셌어요.')
    return view
