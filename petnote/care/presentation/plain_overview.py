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
from care.reporting.overview_charts import day, number

CONTEXT_NAMES = {
    'food_total_consumed_observed': '하루 전체 섭취량', 'meal_consumed_g_observed': '하루 식사 섭취량',
    'treat_consumed_g_observed': '하루 간식 섭취량',
}
EVENT_WORDS = {'medication': '투약', 'veterinary': '병원', 'hygiene': '위생·손질', 'cleaning': '청소',
               'food_change': '먹이 변경', 'environment_change': '환경 변경', 'care_change': '관리 변경', 'growth': '성장'}


def moved(before, recent, unit):
    diff = recent - before
    if not diff:
        return '그대로예요'
    return f'{amount(abs(diff), unit)} ' + ('늘었어요' if diff > 0 else '줄었어요')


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
    points = weight_points(card, report)
    if len(points) > 1:
        (first, a), (_, b) = points[0], points[-1]
        say = f'{korean_date(first)}보다 {moved(a, b, "kg")}' if round(b - a, 3) else f'{korean_date(first)}과 같아요'
    elif points:
        say = f'{korean_date(points[0][0])}에 한 번 쟀어요'
    else:
        say = '잰 기록이 없어요'

    rows, related = [], []
    benchmarks = card.get('weight_benchmarks') or {}
    period = benchmarks.get('period')
    if period and period.get('measurement_days'):
        rows.append(('체중 중앙값', f'{period["median_text"]}kg · {period["measurement_days"]}일 측정'))
    findings = {f['key']: f for f in balance.get('findings') or []}
    comparisons = {r['key']: r for r in (balance.get('chart') or {}).get('comparisons') or []}
    for series in balance.get('daily_context') or []:
        name = CONTEXT_NAMES.get(series['key'], '하루 활동 시간')
        row = comparisons.get(series['key'])
        if not row:
            continue
        unit = row.get('unit') or ''
        before, recent = number(row.get('before')), number(row.get('recent'))
        if row.get('comparable') and before is not None and recent is not None:
            rows.append((name, f'{amount(before, unit)} → {amount(recent, unit)}'))
            if (findings.get(row['key']) or {}).get('sufficient') and before != recent:
                related.append(f'{name}{particle(name)} {moved(before, recent, unit)}')
        elif recent is not None:
            rows.append((name, amount(recent, unit)))
    bcs = benchmarks.get('bcs')
    if bcs:
        rows.append(('체형 점수', f'9점 중 {bcs["score"]}점'))

    observation = ''
    if len(points) > 1 and round(points[-1][1] - points[0][1], 3) and related \
            and points[0][0] < report['start'] <= points[-1][0]:
        observation = (f'{korean_date(points[0][0])}부터 {korean_date(points[-1][0])}까지 체중이 '
                       f'{moved(points[0][1], points[-1][1], "kg")}. 같은 기간에 ' + ', '.join(related) + '.')
    previous_name = report.get('previous_name')
    return {'title': '체중 변화', 'sub': f'{previous_name}부터 추이' if previous_name else '측정 추이',
            'say': say, 'rows': rows, 'observation': observation,
            'legend_boundary': f'점선 오른쪽이 {report.get("current_name") or "최근 기간"}'}


def overview_text(view, report):
    """Question titles and plain answers for the overview template."""
    cards = view['cards']
    days = span_days(report.get('start'), report.get('end'))
    text = {'weight': weight_text(cards, report, days)}

    balance = cards['balance']
    activity = next((r for r in (balance.get('chart') or {}).get('comparisons') or [] if r.get('key') == 'activity_total'), None)
    if activity and activity.get('comparable') and number(activity.get('recent')) is not None:
        big, unit = amount(activity['recent'], ''), '분'
        caption = f'하루 활동 시간 ({report.get("previous_name") or "이전"} {amount(activity["before"], "분")})'
    else:
        unit = balance.get('unit') or ''
        big = amount(balance.get('raw_value'), '') if balance.get('raw_value') is not None else '—'
        caption = (plain_label((balance.get('chart') or {}).get('label')) + ' · 하루 평균') if balance.get('has_data') else '기록 없음'
    if unit == '분' and big not in ('—', '') and (n := number(activity['recent'] if activity and activity.get('comparable') else balance.get('raw_value'))) is not None and 0 < n < 1:
        # A few seconds of activity reads as "0.2분"; say it plainly.
        big, unit = '1분 미만', ''
    text['balance'] = {'title': '식사·활동', 'sub': f'하루 평균 · {report["previous_with"]} 비교' if report.get('previous_with') else '하루 평균',
                       'big': big, 'unit': '' if big == '—' else unit, 'caption': caption, 'foot': sentence(plain_summary(balance.get('summary')))}

    pattern = cards['pattern']
    text['pattern'] = {'title': '생활 패턴', 'sub': '첫 기록 시각 기준',
                       'caption': plain_label((pattern.get('chart') or {}).get('label')),
                       'foot': sentence(plain_summary(pattern.get('summary')))}

    condition = cards['condition']
    checked = (condition.get('coverage') or {}).get('observed_days') or 0
    if condition.get('unit') == '일':
        caption = f'확인한 {checked}일 모두 평소 같음' if condition.get('value') == '0' else f'확인한 {checked}일 중 평소와 다른 날'
    else:
        caption = plain_label(condition.get('change'))
    value = condition.get('value')
    if number(value) is None:
        # The big slot holds numbers only; a label such as "관련 기록" becomes the caption.
        caption = {'관련 기록': '활동 반응·환경 기록만 있어요', '반응 변화': '놀이·훈련 반응이 달라졌어요'}.get(value, '상태를 확인한 기록이 없어요')
        big, big_unit = '—', ''
    else:
        big, big_unit = value, condition.get('unit') or ''
    text['condition'] = {'title': '몸 상태', 'sub': '배변·식욕·활력 변화', 'caption': caption, 'big': big, 'unit': big_unit}

    care = view['care']
    event = cards['care'].get('event') or {}
    foot = ''
    if care.get('event'):
        what = EVENT_WORDS.get(event.get('kind'), care['event'])
        foot = f'{korean_date(event.get("date"))} {what} 기록이 있어요.'
        if care.get('span'):
            foot += f' 전후 {care["span"]}일 기록을 함께 볼 수 있어요.'
    text['care'] = {'title': '병원·관리 이력', 'sub': '투약·병원·손질·청소 이력',
                    'caption': f'{care["date_count"]}일 기록' if care.get('date_count') else '기록 없음', 'foot': foot,
                    'legend': [(kind, EVENT_WORDS.get(kind, label), count) for kind, label, count in care.get('legend') or []]}

    fallback = view.get('fallback') or {}
    text['fallback'] = sentence(plain_summary(fallback.get('text'))) if fallback.get('key') else fallback.get('text', '')
    return text
