"""Easy words for the five overview cards. Charts and numbers stay as computed."""
from care.presentation.evidence import (
    amount,
    korean_date,
    particle,
    plain_label,
    plain_summary,
    sentence,
    span_days,
)
from care.reporting.change import direction
from care.reporting.display_values import measure
from care.reporting.overview_charts import day, number

CONTEXT_NAMES = {
    'food_total_provided_observed': '총 급여량', 'meal_provided_g_observed': '사료 급여량',
    'treat_provided_g_observed': '간식 급여량',
    'food_total_consumed_observed': '총 섭취량', 'meal_consumed_g_observed': '사료 섭취량',
    'treat_consumed_g_observed': '간식 섭취량',
}
EVENT_WORDS = {'water': '물 관리', 'medication': '투약', 'veterinary': '병원·예방접종', 'hygiene': '위생·손질', 'cleaning': '청소',
               'food_change': '식단 변경', 'environment_change': '환경 변경', 'care_change': '관리 방식 변경', 'growth': '성장·생활 단계'}


def moved(before, recent, unit):
    diff = recent - before
    if not diff:
        return '그대로예요'
    shown = amount(abs(diff), unit)
    if unit == 'kg' and max(before, recent) >= 1:
        shown = measure(abs(diff), unit, kind='weight', fixed_unit='kg').text
    return f'{shown} ' + ('늘었어요' if diff > 0 else '줄었어요')


def with_and(word):
    """Return 과 or 와 for the last Hangul syllable of word."""
    last = str(word).rstrip()[-1:]
    return '과' if last and '가' <= last <= '힣' and (ord(last) - 0xAC00) % 28 else '와'


def compared(previous, before, recent, unit):
    """Chip text for a period comparison: "지난주보다 13분 늘었어요" or "지난주와 비슷해요".
    Differences under the limit in care.reporting.change read as similar."""
    if not recent - before:
        return f'{previous}{with_and(previous)} 같아요'
    if direction(before, recent, unit) == 'unchanged':
        return f'{previous}{with_and(previous)} 비슷해요'
    return f'{previous}보다 {moved(before, recent, unit)}'


def weight_points(card, report):
    start, end = report['previous_start'], report['end']
    by_day = {}
    for point in card.get('series') or []:
        observed = day(point.get('date'))
        if observed and start <= observed <= end and number(point.get('value')) is not None:
            by_day[observed] = number(point['value'])
    return sorted(by_day.items())


def weight_text(cards, report, days):
    card, balance = cards['weight'], cards['balance']
    measured_weight = measure(card.get("value"), "kg", kind="weight")
    points = weight_points(card, report)
    if len(points) > 1:
        (first, a), (_, b) = points[0], points[-1]
        if not round(b - a, 3):
            say = f'{korean_date(first)}과 같아요'
        elif direction(a, b, 'kg') == 'unchanged':
            say = f'{korean_date(first)}과 비슷해요'
        else:
            say = f'{korean_date(first)}보다 {moved(a, b, "kg")}'
    elif points:
        say = f'{korean_date(points[0][0])}에 한 번 쟀어요'
    else:
        say = '잰 기록이 없어요'

    previous_name = report.get('previous_name') or '이전'
    current_name = report.get('current_name') or '최근'
    # Each row: what it is, this period's value, and a short note (previous value or basis).
    rows, related = [], []
    benchmarks = card.get('weight_benchmarks') or {}
    period = benchmarks.get('period')
    if period and period.get('measurement_days'):
        measured = period['measurement_days']
        rows.append({'label': f'{current_name} 체중 중앙값', 'value': amount(period["median_text"], "kg"), 'median': True,
                     'note': f'{measured}일 측정'})
    findings = {f['key']: f for f in balance.get('findings') or []}
    comparisons = {r['key']: r for r in (balance.get('chart') or {}).get('comparisons') or []}
    for series in balance.get('daily_context') or []:
        name = CONTEXT_NAMES.get(series['key'], '총 활동 시간')
        row = comparisons.get(series['key'])
        if not row:
            continue
        unit = row.get('unit') or ''
        before, recent = number(row.get('before')), number(row.get('recent'))
        if row.get('comparable') and before is not None and recent is not None:
            rows.append({'label': name, 'value': amount(recent, unit), 'note': f'{previous_name} {amount(before, unit)}'})
            finding = findings.get(row['key']) or {}
            if finding.get('sufficient') and finding.get('change') in ('increase', 'decrease'):
                related.append(f'{name}{particle(name)} {moved(before, recent, unit)}')
        elif recent is not None:
            rows.append({'label': name, 'value': amount(recent, unit), 'note': ''})
    bcs = benchmarks.get('bcs')
    if bcs:
        rows.append({'label': '체형 점수(BCS)', 'value': f'{bcs["score"]}/9점', 'note': ''})

    observation = ''
    if len(points) > 1 and direction(points[0][1], points[-1][1], 'kg') != 'unchanged' and related \
            and points[0][0] < report['start'] <= points[-1][0]:
        observation = (f'{korean_date(points[0][0])}부터 {korean_date(points[-1][0])}까지 체중이 '
                       f'{moved(points[0][1], points[-1][1], "kg")}. 같은 기간에 ' + ', '.join(related) + '.')
    foot = ''
    if len(points) > 1:
        values = [v for _, v in points]
        low, high = amount(min(values), 'kg'), amount(max(values), 'kg')
        foot = (f'{korean_date(points[0][0])}부터 {low}에서 변하지 않았어요.' if low == high
                else f'{korean_date(points[0][0])}부터 {low.removesuffix("kg")}~{high} 사이였어요.')
        if related:
            foot += ' 같은 기간에 ' + ', '.join(related) + '.'
    return {'title': '체중 변화', 'measured': measured_weight, 'sub': f'{previous_name}부터 추이', 'foot': foot,
            'say': say, 'rows': rows, 'observation': observation}


SIGNAL_NAMES = {'signal:toilet:stool': '대변 횟수', 'signal:toilet:urine': '소변 횟수', 'signal:toilet:observed': '배변 횟수(미구분)',
                'water_measured': '음수량'}


def condition_text(card, previous_name):
    """Counted signals as tiles. Only signals with this period's records are shown."""
    tiles = []
    for signal in card.get('signals') or []:
        recent, before, unit = signal['recent'], signal['before'], signal['unit']
        if recent is None:
            continue
        if signal['comparable'] and before is not None:
            note = f'{previous_name} {amount(before, unit)}'
        else:
            note = f'기록한 {signal["recent_days"]}일 기준'
        tiles.append({'key': signal['key'], 'label': SIGNAL_NAMES.get(signal['key'], signal['label']),
                      'value': amount(recent, unit), 'number': amount(recent, ''), 'unit': 'mL' if unit == 'ml' else unit, 'note': note})
    if card.get('changed_days'):
        tiles.append({'key': 'changed_days', 'label': '평소와 다른 날', 'value': card['changed_days'],
                      'number': card['changed_days'], 'unit': '', 'note': '확인한 날 기준'})
    notes = (card.get('chart') or {}).get('events') or []
    if notes:
        latest = max(item['date'] for item in notes)
        tiles.append({'key': 'notes', 'label': '상태 관찰', 'value': f'{len(notes)}건', 'number': str(len(notes)), 'unit': '건',
                      'note': f'최근 {korean_date(latest)}'})
    tiles = tiles[:4]
    note = card.get('latest_note')
    memo = f'최근 메모 · {korean_date(note["date"])} {note["label"]} “{note["text"]}”' if note else ''
    first = tiles[0] if tiles else None
    return {'title': '몸 상태', 'tiles': tiles, 'memo': memo,
            'basis': '기록한 날 기준' if card.get('changed_days') else '기록한 날 기준 평균',
            # Phones show one number: the first counted signal.
            'big': first['number'] if first else '—', 'unit': first['unit'] if first else '',
            'caption': first['label'] if first else '셀 수 있는 기록이 없어요',
            'empty': '이 기간에 배변·음수량·사육 환경·상태 관찰 기록이 없어요.'}


def overview_text(view, report):
    """Question titles and plain answers for the overview template."""
    cards = view['cards']
    days = span_days(report.get('start'), report.get('end'))
    text = {'weight': weight_text(cards, report, days)}

    balance = cards['balance']
    activity = next((r for r in (balance.get('chart') or {}).get('comparisons') or [] if r.get('key') == 'activity_total'), None)
    previous_name = report.get('previous_name') or '이전'
    chip = ''
    if activity and activity.get('comparable') and number(activity.get('recent')) is not None:
        big, unit = amount(activity['recent'], ''), '분'
        caption = '총 활동 시간'
        if number(activity.get('before')) is not None:
            chip = compared(previous_name, number(activity['before']), number(activity['recent']), '분')
    else:
        unit = balance.get('unit') or ''
        big = amount(balance.get('raw_value'), '') if balance.get('raw_value') is not None else '—'
        caption = (plain_label((balance.get('chart') or {}).get('label')) + ' · 기록일 평균') if balance.get('has_data') else '기록 없음'
    if unit == '분' and big not in ('—', '') and (n := number(activity['recent'] if activity and activity.get('comparable') else balance.get('raw_value'))) is not None and 0 < n < 1:
        # A few seconds of activity reads as "0.2분"; say it plainly.
        big, unit = '1분 미만', ''
    if unit == 'ml':
        unit = 'mL'
    text['balance'] = {'title': '급여·활동', 'sub': f'기록일 평균 · {report["previous_with"]} 비교' if report.get('previous_with') else '기록일 평균',
                       'big': big, 'unit': '' if big == '—' else unit, 'caption': caption, 'chip': chip,
                       'foot': sentence(plain_summary(balance.get('summary')))}

    text['pattern'] = {'title': '생활 패턴', 'period': report.get('current_name') or '선택 기간',
                       'foot': '주로 활동한 시각은 점으로 표시돼요. 매일 비슷한 시각에 활동하면 점에 가깝고, 활동 시각이 불규칙할수록 좌우로 넓게 퍼져요.' if view['pattern'] else ''}

    text['condition'] = condition_text(cards['condition'], previous_name)

    care = view['care']
    event = cards['care'].get('event') or {}
    foot = ''
    if care.get('event'):
        what = EVENT_WORDS.get(event.get('kind'), care['event'])
        foot = f'{korean_date(event.get("date"))} {what} 기록이 있어요.'
        if care.get('span'):
            foot += f' 전후 {care["span"]}일 기록을 함께 볼 수 있어요.'
    text['care'] = {'title': '병원·관리 이력', 'sub': '투약·병원·위생·청소 이력',
                    'caption': f'{care["date_count"]}일 기록' if care.get('date_count') else '기록 없음', 'foot': foot,
                    'compare': bool(care.get('event') and care.get('span')),
                    'legend': [(kind, EVENT_WORDS.get(kind, label), count) for kind, label, count in care.get('legend') or []]}

    fallback = view.get('fallback') or {}
    text['fallback'] = sentence(plain_summary(fallback.get('text'))) if fallback.get('key') else fallback.get('text', '')
    return text
