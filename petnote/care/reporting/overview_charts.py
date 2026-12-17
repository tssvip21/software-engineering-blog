"""Read the five authorized report cards into coordinates for the overview."""
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from decimal import InvalidOperation
from math import ceil, exp, isfinite

from care.modules import FOOD_NAMES, MODULES
from .display_values import measure


CLOCK_LABELS = {key: MODULES[key].name for key in ("meal", "treat", "walk", "play", "training", "sleep")}
EVENT_LABELS = {"water": "물 관리", "medication": "투약", "veterinary": "병원·예방접종", "hygiene": "위생·손질", "cleaning": "청소",
                "food_change": "식단 변경", "environment_change": "환경 변경", "care_change": "관리 방식 변경", "growth": "성장·생활 단계"}
STATES = {"usual": "평소와 같음", "different": "평소와 다름", "conflict": "관찰 결과 혼재", "unknown": "확인 불가"}


def number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
        return result if isfinite(result) else None
    except (ValueError, TypeError, InvalidOperation):
        return None


def display(value, places=1):
    result = number(value)
    if result is None:
        return '—'
    if result and abs(result) < 0.1 ** places:
        places = min(12, max(places, -int(f'{abs(result):e}'.split('e')[1])))
    return f'{result:,.{places}f}'.rstrip('0').rstrip('.') if result % 1 else f'{result:,.0f}'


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


def x_position(date, start, end, left, right):
    return round(left + (right - left) * (date - start).days / max(1, (end - start).days), 2)


def comparisons(card):
    return {r["key"]: r for r in card["chart"]["comparisons"]}


def pair_text(row):
    if row["comparable"]:
        return f'{display(row["before"])} → {display(row["recent"])}{row["unit"]}'
    return f'{display(row["recent"])}{row["unit"]}' if row["recent"] is not None else "—"


def weight_view(card, balance, report):
    start, end = report["previous_start"], report["end"]
    # The overview chart plots the last valid measurement of each local day.
    points = list({p["date"]: p for p in card["series"] if start <= day(p["date"]) <= end}.values())
    span = (end - start).days + 1
    px = lambda date: x_position(date, start, end, 6, 394)
    graph = {"start": stamp(start), "end": stamp(end), "ticks": [], "dots": [], "segments": [],
             "tracks": [], "boundary": px(report["start"]), "boundary_label": stamp(report["start"])}
    if points:
        numbers = [p["value"] for p in points]
        lo, hi = min(numbers), max(numbers)
        pad = max((hi - lo) * .12, .025)
        lo, hi = max(0, lo - pad), hi + pad
        for n in (lo, (lo + hi) / 2, hi):
            graph["ticks"].append({"y": round(82 - (n-lo)/(hi-lo)*72, 2), "label": display(n, 2)})
        prev, last_date = None, start
        for p in points:
            date, n = day(p["date"]), p["value"]
            dot = {"x": px(date), "y": round(82 - (n-lo)/(hi-lo)*72, 2), "title": f'{stamp(date)} · {measure(n, "kg", kind="weight").text}'}
            if prev:
                graph["segments"].append({"a": prev, "b": dot, "gap": (date - last_date).days > 1})
            graph["dots"].append(dot)
            prev, last_date = dot, date

    # Compare the endpoints of the displayed measurements. The underlying evidence
    # still retains the most recent measurement-to-measurement comparison.
    change_caption = ""
    observation = ""
    if len(points) > 1:
        delta = round(points[-1]["value"] - points[0]["value"], 3)
        first, last = stamp(points[0]["date"]), stamp(points[-1]["date"])
        change_caption = f"그래프 첫 측정 대비 {delta:+g}kg ({first})" if delta else f"그래프 첫 측정 대비 변화 없음 ({first})"
        if delta and day(points[0]["date"]) < report["start"] <= day(points[-1]["date"]):
            observation = f'{first}–{last} 체중이 {display(abs(delta))}kg {"늘었어요" if delta > 0 else "줄었어요"}.'
    table = []
    related = []
    findings = {f["key"]: f for f in balance["findings"]}
    cmp = comparisons(balance)
    for series in balance.get("daily_context", []):
        daily = {day(p["date"]): p["value"] for p in series["points"] if start <= day(p["date"]) <= end}
        intake = series["unit"] == "g"
        name = {"food_total_provided_observed": "총 급여량", "meal_provided_g_observed": "사료 급여량",
                "treat_provided_g_observed": "간식 급여량", "food_total_consumed_observed": "총 섭취량", "meal_consumed_g_observed": "사료 섭취량",
                "treat_consumed_g_observed": "간식 섭취량"}.get(series["key"], "총 활동 시간")
        row = cmp.get(series["key"])
        if row:
            table.append((name, pair_text(row)))
            if findings[row["key"]]["sufficient"] and row["before"] != row["recent"]:
                diff = row["recent"] - row["before"]
                related.append(f"{name} {diff:+.1f}{row['unit']}")
        if not daily:
            continue
        peak = max(daily.values()) or 1
        width = min(6, 150 / span)
        bars = [{"x": round(px(date) + (-width if intake else 0), 2), "h": round(40*n/peak, 2),
                 "y": round(148-40*n/peak, 2), "title": f'{stamp(date)} · {name} {display(n)}{series["unit"]}'}
                for date, n in sorted(daily.items())]
        graph["tracks"].append({"key": "intake" if intake else "activity", "label": name, "width": width, "bars": bars})
    benchmarks = card.get("weight_benchmarks") or {}
    period = benchmarks.get("period")
    if period:
        center = f"{measure(period['median_text'], 'kg', kind='weight').text} · {period['measurement_days']}일 측정" if period["measurement_days"] else "측정일 없음"
        table.insert(0, ("체중 중앙값", center))
    bcs = benchmarks.get("bcs")
    if bcs:
        table.append(("체형 점수", f"{bcs['score']}/9 · {stamp(bcs['date'])} {bcs['assessor']}"))
    measured = stamp(card.get("measurement_date"))
    if not change_caption and card["chart"]["comparisons"] and card["chart"]["comparisons"][0]["comparable"]:
        change_caption = "지난 측정 대비 " + card["change"]
    note = f'{measured} 측정 · {change_caption or card["change"]}' if measured else "측정 기록 없음"
    return {"graph": graph, "rows": table, "note": note,
            "observation": (observation + " 같은 기간의 두 기간 기록일 평균도 살펴보세요. " + " · ".join(related))
                           if observation and related else ""}


def bar_group(title, members, unit, names=("이전", "최근")):
    entries = [(name, r) for name, r in members if r]
    maximum = max((sum((r[side] or 0) for _, r in entries) for side in ("before", "recent")), default=0)
    periods = []
    for side, caption in zip(("before", "recent"), names):
        parts = []
        offset = 0
        for index, (name, row) in enumerate(entries):
            value = row[side]
            if value is not None:
                width = 100 * value / (maximum or 1)
                parts.append({"index": index, "x": round(offset, 2), "width": round(width, 2),
                              "title": f'{name} {display(value)}{unit}'})
                offset += width
        periods.append({"label": caption, "parts": parts, "values": [r[side] for _, r in entries],
                        "numbers": " · ".join(display(r[side]) for _, r in entries)})
    return {"title": title, "legend": " · ".join(name for name, _ in entries), "names": [name for name, _ in entries],
            "unit": unit, "periods": periods}


def balance_view(card, names=("이전", "최근"), *, include_intake=False):
    cmp = comparisons(card)
    groups = []
    # The API retains consumption data. The overview panel only plots food offered.
    measures = [("consumed", "섭취량")] if include_intake else []
    measures.append(("provided", "급여량"))
    for basis, title in measures:
        members = [(label, cmp.get(f"{module}_{basis}_g_observed")) for module, label in FOOD_NAMES.items()]
        if any(row for _, row in members):
            groups.append(bar_group(title, members, "g", names))
    activity = cmp.get("activity_total")
    if activity or cmp.get("rest_time"):
        groups.append(bar_group("시간", [("총 활동", activity), ("휴식", cmp.get("rest_time"))], "분", names))
    if not groups:
        for key, row in cmp.items():
            if (include_intake or "_consumed_" not in key) and row["recent"] is not None:
                groups.append(bar_group(row["label"], [(row["label"], row)], row["unit"], names))
                break
    if activity and activity["comparable"] and activity["before"] and activity["before"] > 0:
        percent = (activity["recent"] - activity["before"]) / activity["before"] * 100
        value = f"{percent:+.0f}" if abs(percent) >= .5 else "0"
        return {"groups": groups, "value": value.replace("-", "−"), "numeric_value": percent, "unit": "%", "caption": "활동 시간 · " + names[0] + " 대비"}
    return {"groups": groups, "value": card["value"], "numeric_value": card.get("raw_value"), "unit": card["unit"],
            "caption": card["chart"]["label"] + " · 기록일 평균" if card["has_data"] else "기록 없음"}


_DAY = 1440


def clock_density(minutes):
    """Smooth local clock minutes on a circle. Tight schedules keep a narrow kernel."""
    counts = Counter(minutes)
    ordered = sorted(counts)
    # Split only at quiet gaps. Midnight is adjacent to the preceding evening.
    gaps = [(ordered[(i+1) % len(ordered)] - m) % _DAY for i, m in enumerate(ordered)]
    cut = gaps.index(max(gaps)) + 1
    sequence = ordered[cut:] + [m + _DAY for m in ordered[:cut]]
    groups = []
    for minute in sequence:
        if not groups or minute - groups[-1][-1] > 90:
            groups.append([])
        groups[-1].append(minute)

    curve = [0.0] * _DAY
    for group in groups:
        span = group[-1] - group[0]
        # Sparse outliers get a soft trace. Repeated identical times collapse to a dot.
        single = len(group) == 1 and counts[group[0] % _DAY] == 1
        sigma = 26 if single and len(minutes) > 1 else min(42, max(7, span * .38))
        radius = ceil(3 * sigma)
        kernel = [exp(-.5 * (d / sigma) ** 2) for d in range(-radius, radius + 1)]
        for minute in group:
            weight = counts[minute % _DAY]
            for i, value in enumerate(kernel, minute - radius):
                curve[i % _DAY] += weight * value

    peak = max(curve)
    threshold = max(.30 * peak, 1.45 * sum(curve) / _DAY)
    candidates = [m for m, v in enumerate(curve)
                  if v >= threshold and v >= curve[m-1] and v > curve[(m+1) % _DAY]]
    modes = []
    for m in sorted(candidates, key=curve.__getitem__, reverse=True):
        if curve[m] < 1.05 and len(minutes) > 1:
            continue
        if all(min(abs(m-p), _DAY-abs(m-p)) >= 100 for p in modes):
            modes.append(m)
    # One sample per five minutes is less than one SVG pixel. Peaks retain minute precision.
    samples = [round(100 * v / peak) for v in curve[::5]]
    return {"density": samples + samples[:1], "peaks": sorted(modes)}


def pattern_view(card, start, end):
    observed = defaultdict(list)
    for point in card["series"]:
        if start <= day(point["date"]) <= end:
            observed[point["group"]].append(int(point["value"]) % _DAY)
    return [{"label": label, **clock_density(observed[key])}
            for key, label in CLOCK_LABELS.items() if observed[key]]


def condition_view(card, start, end):
    groups = sorted(card.get("observation_grid", []), key=lambda row: (not row["key"].startswith("toilet:"),
                    row["key"] != "observation:appetite", row["key"]))
    # Keep the full period on screen. Longer periods use labelled date ranges.
    length = (end - start).days + 1
    width = max(1, ceil(length / 18))
    rows = []
    for group in groups:
        cells = []
        for i in range(0, length, width):
            first, last = start + timedelta(days=i), min(end, start + timedelta(days=i+width-1))
            states = Counter(group["days"].get((start + timedelta(days=j)).isoformat(), "unknown")
                             for j in range(i, min(i+width, length)))
            state = next(s for s in ("conflict", "different", "usual", "unknown") if states[s])
            interval = stamp(first) if first == last else f"{stamp(first)}–{stamp(last)}"
            note = " · ".join(f"{STATES[s]} {n}일" for s, n in states.items())
            cells.append({"state": state, "title": f'{group["label"]} · {interval} · {note}'})
        rows.append({"label": group["label"], "cells": cells})
    return {"rows": rows, "step": width, "conflict": any(c["state"] == "conflict" for row in rows for c in row["cells"])}


def care_view(card, start, end):
    event = card.get("event", {})
    dates, counts = defaultdict(Counter), Counter()
    for item in card["chart"]["events"]:
        date, kind = day(item["date"]), item["kind"]
        dates[date][kind] += 1
        counts[kind] += 1
    dots = []
    for date, kinds in sorted(dates.items()):
        for lane, (kind, n) in enumerate(sorted(kinds.items())):
            dots.append({"x": x_position(date, start, end, 3, 97), "y": 51 - lane * 8,
                         "kind": kind, "title": f"{stamp(date)} · {EVENT_LABELS[kind]} {n}건"})
    marker = x_position(day(event["date"]), start, end, 3, 97) if event else 50
    return {"dots": dots, "legend": [(k, EVENT_LABELS[k], counts[k]) for k in EVENT_LABELS if counts[k]],
            "date_count": len(dates), "event": EVENT_LABELS.get(event.get("kind")), "date": stamp(event.get("date")),
            "span": event.get("window_days", 0), "marker": max(16, min(marker, 84))}


def overview_fallback(integrated):
    """Summarize only a comparison the cards actually made."""
    coverage = integrated["coverage"]
    if not coverage["records"]:
        if coverage["automatic_records"]:
            return {"text": "자동 기록만 있어요. 직접 확인한 기록이 쌓이면 변화를 비교할 수 있어요."}
        return {"text": "아직 비교할 기록이 없어요."}

    stable = None
    for card in integrated["cards"]:
        if not card["coverage"]["observed_days"] or card["coverage"].get("stale"):
            continue
        changes = set(card.get("changes", ()))
        if card["summary"] and changes.difference({"unchanged", "insufficient", "observation"}):
            return {"key": card["key"], "text": card["summary"]}
        if stable is None and card["summary"] and "unchanged" in changes and any(
            row["comparable"] for row in card["chart"]["comparisons"]
        ):
            stable = card
    if stable:
        return {"key": stable["key"], "text": stable["summary"]}
    return {"text": "기록은 있지만 아직 변화를 비교하기 어려워요. 항목별 근거에서 측정일과 기록값을 확인해 보세요."}


def overview_focus(report, *, include_intake=False):
    cards = {c["key"]: c for c in report["integrated"]["cards"]}
    start, end = report["start"], report["end"]
    return {"cards": cards, "fallback": overview_fallback(report["integrated"]), "weight": weight_view(cards["weight"], cards["balance"], report),
            "balance": balance_view(cards["balance"], (report.get("previous_name") or "이전", report.get("current_name") or "최근"), include_intake=include_intake), "pattern": pattern_view(cards["pattern"], start, end),
            "condition": condition_view(cards["condition"], start, end), "care": care_view(cards["care"], start, end)}


BALANCE_TITLES = {"섭취량": "기록일 평균 섭취량", "급여량": "기록일 평균 급여량", "시간": "기록일 평균 시간"}


def pattern_rows(card):
    """Typical first time and the engine's direction for each clock row."""
    keys = {row["label"]: row["key"] for row in card["chart"]["comparisons"]}
    rows = {}
    for item in card.get("breakdown") or []:
        key = keys.get(item["label"], "")
        label = CLOCK_LABELS.get(key[5:]) if key.startswith("time_") else None
        if label:
            shift = item.get("state")
            rows[label] = {"time": item["value"], "shift": shift if shift in ("later", "earlier") else None}
    return rows


def source_charts(view, report):
    start, end = report['start'], report['end']
    first = report['previous_start']
    days = [(first + timedelta(days=i)).isoformat() for i in range((end-first).days+1)]
    cards = view['cards']
    weight = {p['date']: p['value'] for p in cards['weight']['series']}
    tracks = {item['unit']: {p['date']: p['value'] for p in item['points']}
              for item in cards['balance'].get('daily_context', [])}
    times = defaultdict(list)
    for p in cards['pattern']['series']:
        if start <= day(p['date']) <= end:
            times[CLOCK_LABELS[p['group']]].append(p['value'])
    balance = []
    for group in view['balance']['groups']:
        rows = [period['values'] for period in group['periods']]
        balance.append([group['title'], *rows, max([1] + [sum(v or 0 for v in row) for row in rows]), group['unit']])
    states = {'usual':'u','different':'d','conflict':'x','unknown':'-'}
    condition = {row['label']: ''.join(states[c['state']] for c in row['cells']) for row in view['condition']['rows']}
    event = cards['care'].get('event', {})
    return {'days':days,'start':start.isoformat(),'weight':[weight.get(d) for d in days],
            'eat':[tracks.get('g',{}).get(d) for d in days],'act':[tracks.get('분',{}).get(d) for d in days],
            'balance':balance,'names':[report.get('previous_name') or '이전',report.get('current_name') or '최근'],'times':times,'condition':condition,
            'care':[[p['date'],p['kind']] for p in cards['care']['chart']['events']],
            'marker':event.get('date'),'window':event.get('window_days',0),
            'balance_meta':[{'title': BALANCE_TITLES.get(g['title'], g['title']), 'names': g['names']} for g in view['balance']['groups']],
            'pattern_rows':pattern_rows(cards['pattern']), 'pattern_density':view['pattern'],
            'care_names':{p['kind']: EVENT_LABELS.get(p['kind'], p['kind']) for p in cards['care']['chart']['events']}}
