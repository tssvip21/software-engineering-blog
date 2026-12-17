"""Five complementary views of one animal's *recorded* life.

This module never fills observation gaps, estimates calorie expenditure, assigns a
health score, or converts temporal proximity into a cause. Every plotted point
and every suggested action retains the records that support it. Automatic routine
entries are a separate source of provision settings, not actual observations.
"""
from bisect import bisect_right
from collections import defaultdict
from itertools import accumulate
from datetime import datetime, time, timedelta
from decimal import Decimal
from statistics import median
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from django.urls import reverse
from django.utils import timezone

from care import services
from care.inventory.supplies import filter_rows
from care.models import Activity
from care.modules import FOOD_NAMES, MODULES, SELECTABLE_MODULES, compact, signed_stat_text as signed, stat_text
from care.services.schedule import logical_module

from .observations import completed_interval, food_group, interval_cutoffs, measured_water_ml
from .module_reports import MASS, chronology, eligible, mass_amount, value, weight_benchmarks, weight_observations
from . import periods
from .change import clock_direction, direction as limited_direction
from .stats import bounds, union_seconds

ZERO = Decimal(0)
ACTIVITY = ("walk", "play", "training")
FOOD = ("meal", "treat")
TITLES = (("weight", "체중 변화"), ("balance", "급여·활동"),
          ("pattern", "생활 패턴"), ("condition", "몸 상태"), ("care", "병원·관리 이력"))
EVENT_KINDS = {"food_change", "environment_change", "care_change", "growth"}


def source(row):
    return "automatic" if (row.payload.get("_provenance") or {}).get("source") == "automatic" else "observed"


def actual_time(row, zone=None):
    """Older backfilled routine completions also used the scheduled time."""
    p = row.payload
    provenance = p.get("_provenance") or {}
    if source(row) == "automatic" or provenance.get("time_basis") == "scheduled":
        return False
    if p.get("_entry_kind") == "schedule":
        return False
    if provenance.get("time_basis") == "actual":
        return True
    schedule = p.get("_schedule") or {}
    if schedule and schedule.get("date"):
        zone = zone or row.occurred_at.tzinfo
        if schedule["date"] != row.created_at.astimezone(zone).date().isoformat():
            return False
    return True


def direction(before, recent, unit=None):
    """A difference smaller than the unit's limit in change.py reads as unchanged."""
    return limited_direction(before, recent, unit)


def unique(items):
    return list(dict.fromkeys(items))


def clock_text(minutes):
    minute = int(round(float(minutes))) % 1440
    return f"{minute // 60:02d}:{minute % 60:02d}"


def clock_distance(a, b):
    # Decimal's remainder follows the dividend's sign, unlike integer modulo.
    return ((a - b + 720) % 1440 + 1440) % 1440 - 720


def clock_center(values):
    # A circular medoid cannot turn 23:50 and 00:10 into noon.
    # Identical candidate times have identical costs. Keep first-occurrence order for ties.
    # Daily first-record times are observed to the second. On a doubled, sorted
    # clock, a prefix sum gives the circular distance cost for each candidate.
    if len(set(values)) <= 2:
        pivot = min(dict.fromkeys(values), key=lambda x: sum(abs(clock_distance(y, x)) for y in values))
    else:
        seconds = {minute: int(round(minute * 60)) for minute in values}
        ordered = sorted(seconds[minute] for minute in values)
        count, full_day = len(ordered), 86400
        doubled = ordered + [second + full_day for second in ordered]
        totals = list(accumulate(doubled, initial=0))
        def cost(minute):
            second = seconds[minute]
            start = bisect_right(ordered, second) - 1
            end = start + count
            split = bisect_right(doubled, second + full_day // 2, start, end)
            return ((totals[split] - totals[start]) - second * (split - start)
                    + (second + full_day) * (end - split) - (totals[end] - totals[split]))
        pivot = min(seconds, key=cost)
    center = pivot + Decimal(str(median([clock_distance(x, pivot) for x in values])))
    return (center % 1440 + 1440) % 1440


def point(day, number, ids, *, group, unit, label=None):
    return {"date": day.isoformat(), "value": float(number), "label": label or stat_text(number),
            "group": group, "unit": unit, "ids": unique(ids)}


class Context:
    def __init__(self, member, report, rows, now, *, screen=False):
        self.screen = screen
        self.member, self.room = member, member.room
        self.start, self.end, self.days = report["start"], report["end"], report["days"]
        window = periods.from_report(report)
        self.previous_start, self.previous_end = window.previous_start, window.previous_end
        self.current_name, self.previous_name = window.current_name, window.previous_name
        self.length = window.length
        self.previous_length = window.previous_length
        self.tz = ZoneInfo(self.room.timezone)
        self.lower, self.upper = bounds(self.room, self.previous_start, self.end)
        self.now = now
        self.enabled = set(report["enabled"])
        self.rows = rows
        self.local_dates = {id(row): row.occurred_at.astimezone(self.tz).date() for row in rows}
        self.actual = [a for a in rows if source(a) == "observed"]
        cutoff = periods.previous_cutoff(window, now.astimezone(self.tz))
        compared = periods.comparison_rows(rows, cutoff)
        self.window = [a for a in compared if self.in_periods(self.day(a))]
        self.comparison_actual = self.actual if cutoff is None else [a for a in compared if source(a) == "observed"]
        self.actual_window = [a for a in self.window if source(a) == "observed"]
        self.by_id = {str(a.pk): a for a in rows}
        self.root = reverse("records", args=[self.room.pk])
        self.evidence_rows = {}
        self.record_url_parts = None
        self.facts = []
        self.advice = []

    def few_days(self, facts):
        """Explain, with day counts, why records exist but no change is stated."""
        few = [f for f in facts if f["reason"] == "기록한 날이 적어요"]
        if not few:
            return ""
        return "기록이 적어 아직 비교 전이에요."

    def in_periods(self, day):
        """Days between the two compared periods are not counted as missing or conflicting."""
        return self.previous_start <= day <= self.previous_end or self.start <= day <= self.end

    def day(self, row):
        return self.local_dates[id(row)]

    def url(self, modules=None, start=None, end=None):
        query = {"state": "done", "start": (start or self.previous_start).isoformat(),
                 "end": (end or self.end).isoformat()}
        if modules:
            query["modules"] = ",".join(sorted(modules))
        return self.root + "?" + urlencode(query)

    def record_url(self, ident):
        # Every evidence link uses the same room and UUID route. Resolve the
        # active script/language prefix once, preserving any route suffix.
        if self.record_url_parts is None:
            url = reverse("record_detail", args=[self.room.pk, ident])
            prefix, _, suffix = url.rpartition(ident)
            self.record_url_parts = (prefix, suffix)
        prefix, suffix = self.record_url_parts
        return prefix + ident + suffix

    def evidence(self, ids):
        result = []
        for ident in unique(ids):
            a = self.by_id.get(ident)
            if a is None:
                continue
            if ident not in self.evidence_rows:
                self.evidence_rows[ident] = {"id": ident, "url": self.record_url(ident),
                           "date": self.day(a).isoformat(), "occurred_at": a.occurred_at.astimezone(self.tz).isoformat(),
                           "module": logical_module(a.module),
                           "label": MODULES[a.module].name, "source": source(a)}
                if a.module == "drink" and (ml := measured_water_ml(a)) is not None:
                    self.evidence_rows[ident].update(label="음수량", water_ml=float(ml))
            result.append(self.evidence_rows[ident])
        return result

    def card(self, key, title, *, ids=(), series=None, breakdown=None, state="insufficient",
             value_text="—", raw_value=None, unit="", change="비교할 기록이 더 필요해요", summary="", kind="line",
             facts=(), events=None, modules=()):
        ids = unique(ids)
        recent_days = {self.day(self.by_id[i]) for i in ids if i in self.by_id and self.start <= self.day(self.by_id[i]) <= self.end}
        before_days = {self.day(self.by_id[i]) for i in ids if i in self.by_id and self.previous_start <= self.day(self.by_id[i]) <= self.previous_end}
        series = series or []
        comparisons, bars = [], []
        for fact in facts:
            if self.screen and fact["family"] == "condition":
                continue
            comparisons.append({"key": fact["key"], "label": fact["label"],
                                "before": float(fact["before"]["value"]) if fact["before"]["value"] is not None else None,
                                "recent": float(fact["recent"]["value"]) if fact["recent"]["value"] is not None else None,
                                "unit": fact["unit"], "basis": fact["basis"], "comparable": fact["comparable"],
                                "reason": fact["reason"], "before_days": fact["before"]["days"], "recent_days": fact["recent"]["days"],
                                "daily": [[p["date"].isoformat(), float(p["value"])]
                                          for p in fact["before"]["points"] + fact["recent"]["points"] if p["value"] is not None]})
            for period in ("before", "recent"):
                n = fact[period]["value"]
                if n is not None:
                    bars.append({"label": fact["label"], "value": float(n), "unit": fact["unit"],
                                 "group": fact["key"], "period": period})
        return {"key": key, "title": title, "label": title, "value": value_text, "raw_value": float(raw_value) if raw_value is not None else None, "unit": unit,
                "change": change, "comparison": change, "summary": summary, "state": state, "status": state,
                "has_data": bool(ids), "chart_kind": kind, "series": series, "breakdown": breakdown or [],
                "chart": {"kind": kind, "points": series, "series": series, "bars": bars,
                          "events": events or [], "comparisons": comparisons, "unit": unit, "label": title},
                "evidence_ids": ids, "evidence_url": self.url(modules), "evidence": self.evidence(ids),
                "coverage": {"observed_days": len(recent_days), "comparison_days": len(before_days),
                             "modules": sorted(modules), "missing": sum(f.get("missing", 0) for f in facts)},
                "findings": [{"key": f["key"], "change": f["direction"], "comparable": f["comparable"],
                              "sufficient": f["sufficient"], "reason": f["reason"], "evidence_ids": f["ids"]} for f in facts]}

    def suggest(self, key, text, ids, cards, *, kind="check", priority=5):
        ids = unique(ids)
        if ids:
            self.advice.append({"key": key, "action_key": key, "text": text, "evidence_ids": ids,
                                "card_keys": list(cards), "kind": kind, "priority": priority,
                                "evidence_url": self.url(), "evidence": self.evidence(ids)})


def period_data(points, lo, hi):
    chosen = [p for p in points if lo <= p["date"] <= hi]
    number = sum((p["value"] for p in chosen), ZERO) / len(chosen) if chosen else None
    if chosen and all("numerator" in p and "denominator" in p for p in chosen):
        denominator = sum((p["denominator"] for p in chosen), ZERO)
        number = sum((p["numerator"] for p in chosen), ZERO) / denominator * 100 if denominator else None
    elif chosen and all(p.get("aggregation") == "latest" for p in chosen):
        number = chosen[-1]["value"]
    return {"value": number,
            "total": sum((p["value"] for p in chosen), ZERO) if chosen else None,
            "days": len(chosen), "points": chosen, "ids": unique(i for p in chosen for i in p["ids"]),
            "scope": set(m for p in chosen for m in p.get("scope", ())),
            "sources": set(s for p in chosen for s in p.get("sources", ("observed",)))}


def make_fact(ctx, key, label, unit, points, *, family, modules, basis="기록일 평균", missing=0,
              comparison_scope=True, advice=True):
    before = period_data(points, ctx.previous_start, ctx.previous_end)
    recent = period_data(points, ctx.start, ctx.end)
    reason = ""
    if before["value"] is None or recent["value"] is None:
        reason = "한쪽 기간의 값이 없어요"
    elif before["sources"] != recent["sources"]:
        reason = "기록 출처가 달라요"
    elif comparison_scope and before["scope"] != recent["scope"]:
        reason = "기록한 종류가 달라요"
    elif not (periods.enough_days(before["days"], ctx.previous_length) and periods.enough_days(recent["days"], ctx.length)):
        reason = "기록한 날이 적어요"
    comparable = not reason
    # Two distinct days are the minimum for a repeated observation, not a
    # statistical-significance threshold. Single observations remain visible.
    sufficient = comparable and min(before["days"], recent["days"]) >= 2 and not missing and advice
    result = {"key": key, "label": label, "unit": unit, "family": family, "basis": basis,
              "modules": set(modules), "points": points, "before": before, "recent": recent,
              "ids": unique(before["ids"] + recent["ids"]), "missing": missing,
              "comparable": comparable, "sufficient": sufficient, "reason": reason,
              "direction": direction(before["value"], recent["value"], unit) if comparable else "insufficient"}
    ctx.facts.append(result)
    return result


def rows_fact(ctx, key, label, unit, rows, extractor, *, family, modules, basis="기록일 평균",
              reducer="sum", advice=True, scope=None):
    grouped = defaultdict(list)
    for a in rows:
        grouped[ctx.day(a)].append(a)
    points, missing = [], 0
    for day, items in sorted(grouped.items()):
        known = [(a, extractor(a)) for a in items]
        if any(n is None for _, n in known):
            if ctx.in_periods(day):
                missing += sum(n is None for _, n in known)
            continue
        number = known[-1][1] if reducer == "last" else sum((n for _, n in known), ZERO)
        if reducer == "mean":
            number /= len(known)
        points.append({"date": day, "value": number, "ids": [str(a.pk) for a, _ in known],
                       "scope": {scope(a) if scope else logical_module(a.module) for a, _ in known},
                       "sources": {source(a) for a, _ in known}})
    return make_fact(ctx, key, label, unit, points, family=family, modules=modules, basis=basis,
                     missing=missing, advice=advice)


def interval_points(rows, tz, lower, upper, now, *, in_periods=None, include_partial=False):
    """Split observed intervals by local date and merge overlaps."""
    intervals, ids, scopes = defaultdict(list), defaultdict(set), defaultdict(set)
    partial_days = set()
    missing = 0
    for a in rows:
        if a.payload.get("_entry_kind") == "schedule":
            continue
        interval = completed_interval(a, now)
        if not actual_time(a, tz) or interval is None:
            day = a.occurred_at.astimezone(tz).date()
            if lower <= a.occurred_at < upper and (in_periods is None or in_periods(day)):
                missing += 1
                partial_days.add(day)
            continue
        begin, finish = interval
        begin, finish = max(begin, lower.timestamp()), min(finish, upper.timestamp())
        if finish <= begin:
            continue
        day = datetime.fromtimestamp(begin, tz).date()
        while datetime.combine(day, time.min, tz).timestamp() < finish:
            left = datetime.combine(day, time.min, tz).timestamp()
            right = datetime.combine(day + timedelta(days=1), time.min, tz).timestamp()
            astart, aend = max(begin, left), min(finish, right)
            if aend > astart:
                intervals[day].append((astart, aend))
                ids[day].add(str(a.pk))
                scopes[day].add(a.module)
            day += timedelta(days=1)
    points = [{"date": d, "value": union_seconds(parts) / 60, "ids": sorted(ids[d]),
               "scope": scopes[d], "sources": {"observed"}} for d, parts in sorted(intervals.items())
              if (include_partial or d not in partial_days) and (in_periods is None or in_periods(d))]
    return points, missing


def interval_fact(ctx, rows, key, label, *, family="activity"):
    points, missing = interval_points(rows, ctx.tz, ctx.lower, ctx.upper, ctx.now, in_periods=ctx.in_periods)
    return make_fact(ctx, key, label, "분", points, family=family, modules={a.module for a in rows}, missing=missing)


def quantitative_facts(ctx):
    for module in FOOD:
        rows = [a for a in ctx.window if a.module == module]
        for src in ("observed", "automatic"):
            chosen = [a for a in rows if source(a) == src]
            if not chosen:
                continue
            prefix = "자동 " if src == "automatic" else ""
            for consumed, suffix in ((False, "급여량"), (True, "섭취량")):
                if consumed and (ctx.screen or src == "automatic"):
                    continue
                # Only one physical unit within a fact. Non-mass inputs remain
                # usable, with piece counts kept separate by food identity.
                units = set("g" if mass_amount(a, consumed=consumed) is not None else a.payload.get("unit") for a in chosen)
                for unit in sorted(u for u in units if u in ("g", "ml", "piece")):
                    subset = [a for a in chosen if (mass_amount(a, consumed=consumed) is not None if unit == "g" else a.payload.get("unit") == unit and mass_amount(a, consumed=consumed) is None)]
                    if unit == "g":
                        # A missing amount in a mass-based record makes that
                        # day's sum partial, rather than invisibly smaller.
                        selected_ids = {a.pk for a in subset}
                        subset += [a for a in chosen if a.pk not in selected_ids and a.payload.get("unit") in MASS]
                    if not subset:
                        continue
                    extractor = (lambda a, c=consumed: mass_amount(a, consumed=c)) if unit == "g" else (lambda a, c=consumed: value(a.payload.get("consumed" if c else "quantity")))
                    if not any(extractor(a) is not None for a in subset):
                        continue
                    products = defaultdict(list)
                    for a in subset:
                        identity = food_group(a) if unit == "piece" else ""
                        products[identity].append(a)
                    for identity, product_rows in sorted(products.items()):
                        product_label = str(product_rows[-1].payload.get("food_name") or "제품 미상")
                        fact = rows_fact(ctx, f"{module}_{'consumed' if consumed else 'provided'}_{unit}_{src}" + (":" + identity if identity else ""),
                                        prefix + FOOD_NAMES[module] + " " + suffix + (" · " + product_label if identity else ""),
                                        "개" if unit == "piece" else unit, product_rows, extractor,
                                        family="consumed" if consumed else "provided", modules={module}, advice=src == "observed")
                        if identity == "제품 미상":
                            fact.update(comparable=False, sufficient=False, direction="insufficient", reason="같은 제품인지 확인할 수 없어요")
            if ctx.screen:
                continue
            paired = [a for a in chosen if source(a) == "observed" and mass_amount(a) is not None
                      and mass_amount(a, consumed=True) is not None and mass_amount(a, consumed=True) <= mass_amount(a)]
            if paired:
                for kind, label, extract in (
                    ("offered", "기록일 평균 급여량", lambda a: mass_amount(a)),
                    ("eaten", "기록일 평균 섭취량", lambda a: mass_amount(a, consumed=True)),
                    ("left", "기록일 평균 잔여량", lambda a: mass_amount(a) - mass_amount(a, consumed=True)),
                ):
                    fact = rows_fact(ctx, f"{module}_paired_{kind}", FOOD_NAMES[module] + " " + label,
                                     "g", paired, extract, family="paired", modules={module}, basis="급여·섭취량을 모두 기록한 날 평균")
                    # A growing/shrinking subset of meals with known consumption
                    # must not masquerade as the animal's changing intake.
                    unpaired = len(chosen) - len(paired)
                    if unpaired:
                        fact["missing"] += unpaired
                        fact["sufficient"] = False
    for src in ("observed", "automatic"):
        food_rows = [a for a in ctx.window if a.module in FOOD and source(a) == src]
        if len({a.module for a in food_rows}) < 2:
            continue
        for consumed in (False, True):
            if consumed and (ctx.screen or src == "automatic"):
                continue
            if not any(mass_amount(a, consumed=consumed) is not None for a in food_rows):
                continue
            rows_fact(ctx, f"food_total_{'consumed' if consumed else 'provided'}_{src}",
                      ("자동 " if src == "automatic" else "") + ("총 섭취량" if consumed else "총 급여량"),
                      "g", food_rows, lambda a, c=consumed: mass_amount(a, consumed=c),
                      family="food_total", modules={a.module for a in food_rows}, advice=src == "observed")
    activity_lower, rest_lower = interval_cutoffs(ctx.lower)
    activity = [a for a in ctx.comparison_actual if a.module in ACTIVITY and activity_lower <= a.occurred_at < ctx.upper]
    if activity:
        interval_fact(ctx, activity, "activity_total", "총 활동 시간")
        for module in ACTIVITY:
            selected = [a for a in activity if a.module == module]
            if selected:
                interval_fact(ctx, selected, module + "_time", MODULES[module].name + " 시간")
    rest = [a for a in ctx.comparison_actual if a.module == "sleep" and a.payload.get("_entry_kind") != "schedule"
            and rest_lower <= a.occurred_at < ctx.upper]
    if rest:
        interval_fact(ctx, rest, "rest_time", "휴식 시간", family="rest")
    measured = [a for a in ctx.actual_window if a.module == "drink"]
    if measured:
        rows_fact(ctx, "water_measured", "음수량", "ml", measured, measured_water_ml,
                  family="water", modules={"drink"})
    environments = defaultdict(list)
    for a in ctx.actual_window:
        if a.module == "environment":
            p = a.payload
            environments[(p.get("metric"), str(p.get("location") or "위치 없음"))].append(a)
    for (metric, location), rows in sorted(environments.items(), key=lambda item: str(item[0])):
        if metric not in ("temperature", "humidity", "light", "ph"):
            continue
        label, unit = {"temperature": ("온도", "°C"), "humidity": ("습도", "%"), "light": ("조명 시간", "시간"), "ph": ("수질 pH", "pH")}[metric]
        def env_value(a, metric=metric):
            n, u = value(a.payload.get("value"), negative=metric == "temperature"), a.payload.get("unit")
            if n is None:
                return None
            if metric == "temperature":
                return (n - 32) * Decimal(5) / 9 if u == "F" else n if u == "C" else None
            return n if u == {"humidity": "percent", "light": "hours", "ph": "ph"}[metric] else None
        fact = rows_fact(ctx, f"environment:{metric}:{location}", label + " · " + location, unit,
                         rows, env_value, family="environment", modules={"environment"}, reducer="last" if metric == "ph" else "mean",
                         basis="같은 위치의 마지막 측정" if metric == "ph" else "같은 위치의 측정일 평균", advice=False)
        if metric == "ph":
            for p in fact["points"]:
                p["aggregation"] = "latest"
            for side, lo, hi in (("before", ctx.previous_start, ctx.previous_end), ("recent", ctx.start, ctx.end)):
                fact[side] = period_data(fact["points"], lo, hi)
            fact["direction"] = direction(fact["before"]["value"], fact["recent"]["value"], fact["unit"]) if fact["comparable"] else "insufficient"


def fact_breakdown(fact):
    n = fact["recent"]["value"]
    delta = n - fact["before"]["value"] if fact["comparable"] else None
    return {"key": fact["key"], "label": fact["label"], "value": stat_text(n) if n is not None else "—",
            "unit": fact["unit"], "change": signed(delta) if delta is not None else fact["reason"],
            "state": fact["direction"], "basis": fact["basis"],
            "before_days": fact["before"]["days"], "recent_days": fact["recent"]["days"]}


def fact_series(fact):
    return [point(p["date"], p["value"], p["ids"], group=fact["key"], unit=fact["unit"])
            for p in fact["points"]]


def activity_totals(ctx, rows, play_time):
    """Count sessions separately from elapsed minutes and training repetitions."""
    totals = {}
    play_points = play_time["points"] if play_time else []
    if play_time and play_time["missing"]:
        # Preserve timed sessions in the total without comparing incomplete days.
        play_points, _ = interval_points([a for a in ctx.comparison_actual if a.module == "play"],
                                         ctx.tz, ctx.lower, ctx.upper, ctx.now, include_partial=True)
    for side, lo, hi in (("before", ctx.previous_start, ctx.previous_end), ("recent", ctx.start, ctx.end)):
        plays = 0
        attempts = successes = None
        for a in rows:
            if not lo <= ctx.day(a) <= hi:
                continue
            if a.module == "play":
                plays += 1
                continue
            tried, done = value(a.payload.get("attempts")), value(a.payload.get("successes"))
            if tried and done is not None and 0 <= done <= tried:
                attempts = (attempts or 0) + int(tried)
                successes = (successes or 0) + int(done)
        minutes = period_data(play_points, lo, hi)["total"]
        totals[side] = {"play_count": plays or None, "play_minutes": float(minutes) if minutes is not None else None,
                        "attempts": attempts, "successes": successes}
    return totals


def balance_card(ctx):
    sessions = [a for a in ctx.actual_window if a.module in ("play", "training")
                and a.payload.get("_entry_kind") != "schedule"]
    facts = [f for f in ctx.facts if f["family"] in ("provided", "consumed", "food_total", "activity", "rest")]
    displayed = [f for f in facts if not (f["family"] == "activity" and f["key"] != "activity_total")]
    activity = next((f for f in facts if f["key"] == "activity_total"), None)
    components = [f for f in facts if f["family"] == "activity" and f["key"] != "activity_total"]
    activity_composition = bool(activity and activity["direction"] == "unchanged"
                                and {f["direction"] for f in components} >= {"increase", "decrease"})
    food_composition = False
    for total in (f for f in facts if f["family"] == "food_total" and f["direction"] == "unchanged" and "automatic" not in f["key"]):
        basis = "consumed" if "consumed" in total["key"] else "provided"
        parts = [f for f in facts if f["key"] in {f"{m}_{basis}_g_observed" for m in FOOD}]
        food_composition |= {f["direction"] for f in parts} >= {"increase", "decrease"}
    composition = activity_composition or food_composition
    changed = [f for f in displayed if f["direction"] in ("increase", "decrease")]
    if composition:
        summary = "전체 활동 시간은 같지만 활동 종류가 바뀌었어요." if activity_composition else "총량은 같지만 사료와 간식 비율이 바뀌었어요."
        state, change = "ready", "구성 변화"
    elif changed:
        pieces = [f["label"] + (" 증가" if f["direction"] == "increase" else " 감소") for f in changed[:2]]
        summary = " · ".join(pieces) + "."
        state, change = ("ready" if all(f["sufficient"] for f in changed) else "partial"), "양의 변화"
    elif any(f["comparable"] for f in facts):
        summary, state, change = "비교 가능한 기록이 이전과 비슷해요.", "unchanged", "변화 없음"
        if ctx.few_days(facts):
            summary += " 나머지 항목은 기록한 날이 적어 비교하지 않았어요."
    elif facts:
        summary = ctx.few_days(facts) or "한쪽 기간의 기록이 부족해 아직 비교할 수 없어요."
        state, change = "partial", "비교 범위 확인"
    else:
        summary, state, change = "급여량이나 활동 시간을 남기면 변화를 비교할 수 있어요.", "insufficient", "자료 부족"
    primary = activity if activity and activity["recent"]["value"] is not None else next((f for f in displayed if f["recent"]["value"] is not None), None)
    shown = stat_text(primary["recent"]["value"]) if primary else "—"
    # Untimed sessions and unknown quantities still belong in the source list.
    related = [a for a in ctx.actual_window if a.module in FOOD + ACTIVITY + ("sleep",)
               and a.payload.get("_entry_kind") != "schedule"]
    ids = unique([i for f in facts for i in f["ids"]] + [str(a.pk) for a in related])
    modules = {m for f in facts for m in f["modules"]} | {a.module for a in related}
    out = ctx.card("balance", "급여·활동", ids=ids, series=fact_series(primary) if primary else [],
                   breakdown=[fact_breakdown(f) for f in facts], state=state, value_text=shown, raw_value=primary["recent"]["value"] if primary else None,
                   unit=primary["unit"] if primary else "", change=change, summary=summary, kind="bars",
                   facts=facts, modules=modules)
    out["chart"]["label"] = primary["label"] if primary else "기록된 활동량"
    # These observations share a calendar with the weight chart, each with its own unit.
    indexes = {f["key"]: f for f in facts}
    out["activity_totals"] = activity_totals(ctx, sessions, indexes.get("play_time"))
    food_keys = (("food_total_provided_observed", "meal_provided_g_observed", "treat_provided_g_observed")
                 if ctx.screen else ("food_total_consumed_observed", "meal_consumed_g_observed", "treat_consumed_g_observed"))
    intake = next((indexes[key] for key in food_keys
                   if key in indexes and indexes[key]["recent"]["days"]), None)
    out["daily_context"] = [{"key": fact["key"], "label": fact["label"], "unit": fact["unit"],
                             "points": fact_series(fact)} for fact in (intake, activity) if fact]
    out["changes"] = ["composition"] if composition else ["amount"] if changed else ["unchanged"] if state == "unchanged" else ["insufficient"]
    out["coverage"]["automatic_records"] = sum(source(a) == "automatic" for a in ctx.window if a.module in FOOD)
    for module in FOOD:
        paired = {f["key"].rsplit("_", 1)[-1]: f for f in ctx.facts if f["key"].startswith(module + "_paired_")}
        if len(paired) != 3 or not all(f["sufficient"] for f in paired.values()):
            continue
        offered, eaten, left = (paired[k] for k in ("offered", "eaten", "left"))
        if left["direction"] == "increase" and offered["direction"] == "increase" and eaten["direction"] == "unchanged":
            ctx.suggest("review_food_portion_" + module,
                        "먹은 양은 같은데 급여량이 늘어 남긴 양이 많아졌어요. 급여 프리셋을 확인해 보세요.",
                        left["ids"], ("balance", "weight"), priority=2)
        elif left["direction"] == "increase" and offered["direction"] == "unchanged" and eaten["direction"] == "decrease":
            ctx.suggest("review_intake_" + module,
                        "준 양은 같은데 먹은 양이 줄었어요. 줄기 시작한 날의 식욕·배변 기록을 함께 확인해 주세요.",
                        left["ids"], ("balance", "condition"), priority=1)
        elif offered["direction"] in ("increase", "decrease") and eaten["direction"] in ("increase", "decrease") and offered["direction"] != eaten["direction"]:
            ctx.suggest("review_intake_" + module,
                        "준 양과 먹은 양이 서로 다르게 바뀌었어요. 급여 프리셋과 섭취 기록을 함께 확인해 주세요.",
                        offered["ids"] + eaten["ids"], ("balance", "condition"), kind="conflict", priority=0)
            out["changes"].append("conflict")
    return out


def weight_card(ctx, benchmarks=None):
    if "weight" not in ctx.enabled:
        return ctx.card("weight", "체중 변화", summary="체중 항목을 켜면 체중 변화를 볼 수 있어요.")
    values, scored = weight_observations(ctx.actual)
    if benchmarks is None:
        benchmarks, _ = weight_benchmarks(ctx.room, values, scored, ctx.start, ctx.end)
    bcs = benchmarks["bcs"]
    score_ids, breakdown = [], []
    if bcs:
        score_ids = [bcs["record_id"]]
        breakdown.append({"label": "체형 점수(BCS)", "value": str(bcs["score"]), "unit": "/9",
                          "change": bcs["date"] + " · " + bcs["assessor"], "state": "observed"})
    if not values:
        summary = "체중을 측정해 남기면 이 기간의 중앙값과 변화를 볼 수 있어요."
        if bcs:
            summary = "체형 점수는 기록되어 있어요. 체중 변화는 체중을 측정한 날부터 볼 수 있어요."
        card = ctx.card("weight", "체중 변화", ids=score_ids, breakdown=breakdown, summary=summary,
                        state="partial" if bcs else "insufficient", modules={"weight"})
        card["weight_benchmarks"] = benchmarks
        return card
    latest, n = values[-1]
    previous, old = values[-2] if len(values) > 1 else (None, None)
    delta = n - old if old is not None else None
    trend = direction(old, n, "kg")
    chart_values = [(a, v) for a, v in values if ctx.previous_start <= ctx.day(a) <= ctx.end]
    if not chart_values:
        chart_values = values[-2:]
    ids = [str(a.pk) for a, _ in chart_values] + score_ids
    ids += [entry["id"] for entry in benchmarks["recent_measurements"]]
    # Animals under 1kg read in grams: "+2 g", not "+0.002 kg".
    change = ((signed(delta * 1000) + " g") if max(n, old) < 1 else (signed(delta) + " kg")) if delta is not None else "측정 1회"
    summary = f"{ctx.day(latest).strftime('%m.%d')} 측정값이에요."
    if previous:
        if not delta:
            summary += " 지난 측정과 같아요."
        elif trend == "unchanged":
            summary += " 지난 측정과 비슷해요."
        else:
            summary += f" 지난 측정과 {max(0, (ctx.day(latest)-ctx.day(previous)).days)}일 간격으로 {change} 달라졌어요."
        interval = [a for a in ctx.actual if previous.occurred_at < a.occurred_at <= latest.occurred_at]
        for module in FOOD:
            selected = [a for a in interval if a.module == module]
            if not selected:
                continue
            for consumed, basis in ((False, "급여량"), (True, "섭취량")):
                if consumed and ctx.screen:
                    continue
                numbers = [mass_amount(a, consumed=consumed) for a in selected]
                if all(v is not None for v in numbers):
                    breakdown.append({"label": "지난 측정 이후 " + FOOD_NAMES[module] + " " + basis,
                                      "value": stat_text(sum(numbers, ZERO)), "unit": "g",
                                      "change": "관련 기록", "state": "context"})
                    ids += [str(a.pk) for a in selected]
        activity_intervals, activity_ids = [], []
        for a in ctx.actual:
            if a.module not in ACTIVITY or not actual_time(a, ctx.tz):
                continue
            interval = completed_interval(a, ctx.now)
            if interval is None:
                continue
            begin, finish = interval
            clipped = max(begin, previous.occurred_at.timestamp()), min(finish, latest.occurred_at.timestamp())
            if clipped[1] > clipped[0]:
                activity_intervals.append(clipped)
                activity_ids.append(str(a.pk))
        if activity_intervals:
            breakdown.append({"label": "지난 측정 이후 총 활동 시간", "value": stat_text(union_seconds(activity_intervals) / 60),
                              "unit": "분", "change": "실제 시각 기준", "state": "context"})
            ids += activity_ids
    else:
        summary += " 측정이 한 번뿐이라 아직 변화를 알 수 없어요."
    state = "unchanged" if trend == "unchanged" else "ready" if len(values) >= 3 else "partial"
    out = ctx.card("weight", "체중 변화", ids=ids,
                   series=[point(ctx.day(a), v, [str(a.pk)], group="weight", unit="kg") for a, v in chart_values],
                   breakdown=breakdown, state=state, value_text=compact(n), raw_value=n, unit="kg", change=change, summary=summary,
                   modules={"weight"} | {a.module for a in ctx.actual_window if a.module in FOOD + ACTIVITY})
    out["weight_benchmarks"] = benchmarks
    out["changes"] = [trend]
    out["measurement_date"] = ctx.day(latest).isoformat()
    out["coverage"]["stale"] = ctx.day(latest) < ctx.start
    out["chart"]["comparisons"] = [{"key": "weight", "label": "체중",
                                    "before": float(old) if old is not None else None, "recent": float(n),
                                    "unit": "kg", "basis": "직전·최근 측정", "comparable": previous is not None}]
    three_day_direction = benchmarks["recent_change"]["three_day_direction"]
    if three_day_direction in ("increase", "decrease") and ctx.day(latest) >= ctx.start:
        ctx.suggest("review_weight_measurements",
                    "체중이 여러 측정에서 " + ("늘었어요." if three_day_direction == "increase" else "줄었어요.") + " 그 사이 급여·활동 기록을 함께 살펴보세요.",
                    [entry["id"] for entry in benchmarks["recent_measurements"]], ("weight", "balance"), priority=4)
    return out


def timing_card(ctx):
    groups = defaultdict(lambda: defaultdict(list))
    excluded = 0
    for a in ctx.actual_window:
        if a.module not in FOOD + ACTIVITY + ("sleep",):
            continue
        if not actual_time(a, ctx.tz):
            excluded += 1
            continue
        if a.module == "sleep" and value(a.payload.get("minutes")) is None:
            continue
        groups[a.module][ctx.day(a)].append(a)
    series = []
    for module, days in sorted(groups.items()):
        for day, records in sorted(days.items()):
            records.sort(key=chronology)
            for record in records:
                at = record.occurred_at.astimezone(ctx.tz)
                series.append(point(day, at.hour * 60 + at.minute, [str(record.pk)], group=module,
                                    unit="시각", label=at.strftime("%H:%M")))
    ids = [ident for entry in series for ident in entry["ids"]]
    if ctx.screen:
        out = ctx.card("pattern", "생활 패턴", ids=ids, series=series, kind="density",
                       state="ready" if ids else "insufficient", modules=set(groups))
        out["coverage"]["excluded_scheduled_times"] = excluded
        out["changes"] = []
        return out
    facts, gaps = [], []
    for module, days in sorted(groups.items()):
        points = []
        for day, records in sorted(days.items()):
            a = records[0]
            local = a.occurred_at.astimezone(ctx.tz)
            minute = Decimal(local.hour * 60 + local.minute) + Decimal(local.second) / 60
            points.append({"date": day, "value": minute, "ids": [str(a.pk)], "scope": {module}, "sources": {"observed"}})
            meal_times = sorted({a.occurred_at for a in records}) if module == "meal" else []
            if len(meal_times) >= 2:
                intervals = [Decimal(str((b - a).total_seconds())) / 60 for a, b in zip(meal_times, meal_times[1:])]
                gaps.append({"date": day, "value": sum(intervals, ZERO) / len(intervals), "ids": [str(a.pk) for a in records],
                             "scope": {module}, "sources": {"observed"}})
        fact = make_fact(ctx, "time_" + module, MODULES[module].name, "시각", points,
                         family="timing", modules={module}, basis="날짜별 첫 실제 기록의 대표 시각")
        for side in ("before", "recent"):
            numbers = [p["value"] for p in fact[side]["points"]]
            if numbers:
                center = clock_center(numbers)
                fact[side]["value"] = center
                fact[side]["spread"] = sum(abs(clock_distance(n, center)) for n in numbers) / len(numbers)
        if fact["comparable"]:
            fact["shift"] = clock_distance(fact["recent"]["value"], fact["before"]["value"])
            fact["direction"] = clock_direction(fact["shift"])
            fact["spread_change"] = direction(fact["before"]["spread"], fact["recent"]["spread"], "시각")
        facts.append(fact)
    gap_fact = make_fact(ctx, "meal_gaps", "사료 급여 간격", "분", gaps,
                         family="timing_gap", modules={"meal"}, basis="하루 두 번 이상 기록한 날 평균") if gaps else None
    changed = [f for f in facts if f["comparable"] and f["direction"] != "unchanged"]
    spread_changed = [f for f in facts if f["comparable"] and f["spread_change"] != "unchanged"]
    if changed:
        summary = " · ".join(f["label"] + (" 늦어짐" if f["direction"] == "later" else " 빨라짐") for f in changed[:2]) + "."
        lead, state, change = changed[0], "ready" if all(f["sufficient"] for f in changed) else "partial", "시간대 이동"
    elif spread_changed:
        lead, state, change = spread_changed[0], "partial", "시각 편차 변화"
        summary = lead["label"] + (" 시각이 들쭉날쭉해졌어요." if lead["spread_change"] == "increase" else " 시각이 더 일정해졌어요.")
    elif gap_fact and gap_fact["comparable"] and gap_fact["direction"] != "unchanged":
        lead = next((f for f in facts if f["recent"]["value"] is not None), None)
        state, change = "ready" if gap_fact["sufficient"] else "partial", "사료 급여 간격 변화"
        summary = "하루 두 번 이상 기록한 날의 사료 급여 간격이 " + ("길어졌어요." if gap_fact["direction"] == "increase" else "짧아졌어요.")
    elif any(f["comparable"] for f in facts):
        lead = next(f for f in facts if f["comparable"])
        state, change, summary = "unchanged", "시간대 유지", "처음 기록한 시각이 이전과 비슷해요."
    else:
        lead = next((f for f in facts if f["recent"]["value"] is not None), None)
        state, change = "partial" if facts else "insufficient", "비교 자료 부족"
        summary = ctx.few_days(facts) or "시각을 함께 남기면 하루 흐름을 볼 수 있어요."
    breakdown = []
    for f in facts:
        breakdown.append({"label": f["label"], "value": clock_text(f["recent"]["value"]) if f["recent"]["value"] is not None else "—",
                          "unit": "", "change": signed(f["shift"]) + "분" if f["comparable"] else f["reason"], "state": f["direction"]})
    if gap_fact:
        breakdown.append(fact_breakdown(gap_fact))
    else:
        breakdown.append({"label": "사료 급여 간격", "value": "보류", "unit": "", "change": "하루에 두 번 이상 사료 급여 시각을 남기면 볼 수 있어요.", "state": "insufficient"})
    out = ctx.card("pattern", "생활 패턴", ids=ids, series=series, breakdown=breakdown, state=state,
                   value_text=clock_text(lead["recent"]["value"]) if lead and lead["recent"]["value"] is not None else "—",
                   unit="시각", change=change, summary=summary, kind="line", facts=facts + ([gap_fact] if gap_fact else []),
                   modules=set(groups))
    out["time_minutes"] = float(lead["recent"]["value"]) if lead and lead["recent"]["value"] is not None else None
    out["chart"]["label"] = lead["label"] if lead else "첫 기록 시각"
    out["coverage"].update(excluded_scheduled_times=excluded, meal_interval_days=len(gaps))
    out["changes"] = ["time"] if changed or spread_changed or (gap_fact and gap_fact["comparable"] and gap_fact["direction"] != "unchanged") else ["unchanged"] if state == "unchanged" else ["insufficient"]
    shifting = [f for f in changed if f["sufficient"] and f.get("spread_change") == "increase"]
    if len(shifting) >= 2 and len({f["direction"] for f in shifting}) == 1:
        names = "·".join(f["label"] for f in shifting[:2])
        ctx.suggest("review_routine_timing", names + "의 첫 기록 시간대가 바뀌고 시각도 들쭉날쭉해졌어요. 생활 리듬이 바뀌었는지 살펴보세요.",
                    [i for f in shifting for i in f["ids"]], ("pattern",), priority=5)
    return out


def observation_rows(ctx):
    known, notes = defaultdict(list), []
    for a in ctx.actual_window:
        p = a.payload
        if a.module == "toilet":
            kind = p.get("kind", "observed")
            label = {"stool": "대변", "urine": "소변", "observed": "배변"}.get(kind, "배변")
            known[("toilet:" + kind, label)].append((a, p.get("condition", "unknown")))
        elif a.module == "observation" and not event_kind(a):
            category = p.get("category", "other")
            label = {"appetite": "식욕", "energy": "활동성", "behavior": "행동", "skin": "피부·털", "other": "기타 관찰"}.get(category, "기타 관찰")
            known[("observation:" + category, label)].append((a, p.get("condition", "unknown")))
            if p.get("detail") or a.note:
                notes.append(a)
        elif a.module == "shedding":
            notes.append(a)
        elif a.module == "reproduction" and not event_kind(a):
            # Retired life-event records retain their original text/meaning.
            # An old egg/heat field is not an automatically inferred symptom.
            notes.append(a)
    return known, notes


TOILET_KINDS = (("stool", "대변"), ("urine", "소변"), ("observed", "배변(미구분)"))


def body_signals(ctx):
    """Counted signals for the overview: toilet visits per recorded day and measured water.
    Same comparison rules as other facts."""
    facts = []
    toilet_days = defaultdict(list)
    for a in ctx.actual_window:
        if a.module == "toilet":
            toilet_days[ctx.day(a)].append(a)
    kinds = {a.payload.get("kind") or "observed" for rows in toilet_days.values() for a in rows}
    for kind, label in TOILET_KINDS:
        if kind not in kinds:
            continue
        # A day with any toilet record counts; a kind not seen that day counts as zero.
        points = [{"date": day, "value": Decimal(sum((a.payload.get("kind") or "observed") == kind for a in rows)),
                   "ids": [str(a.pk) for a in rows], "scope": {"toilet"}, "sources": {"observed"}}
                  for day, rows in sorted(toilet_days.items())]
        facts.append(make_fact(ctx, "signal:toilet:" + kind, label + " 횟수", "회", points, family="signal",
                               modules={"toilet"}, basis="배변을 기록한 날 평균", advice=False))
    water = next((f for f in ctx.facts if f["key"] == "water_measured"), None)
    if water:
        facts.append(water)
    # Measured surroundings (cage, tank) matter for birds and reptiles: temperature first.
    environment = sorted((f for f in ctx.facts if f["family"] == "environment"),
                         key=lambda f: (":temperature:" not in f["key"], f["key"]))
    return facts + environment[:2]


def latest_note(ctx):
    """The newest words a person wrote about the animal's state in the current period."""
    labels = {"appetite": "식욕", "energy": "활동성", "behavior": "행동", "skin": "피부·털"}
    written = []
    for a in ctx.actual_window:
        if not ctx.start <= ctx.day(a) <= ctx.end or a.module not in ("toilet", "observation") or event_kind(a):
            continue
        text = str(a.payload.get("detail") or a.note or "").strip()
        if text:
            label = (dict(TOILET_KINDS).get(a.payload.get("kind") or "observed") if a.module == "toilet"
                     else labels.get(a.payload.get("category"), "메모"))
            written.append((a.occurred_at, {"id": str(a.pk), "date": ctx.day(a).isoformat(), "label": label, "text": text[:80]}))
    return max(written, key=lambda item: item[0])[1] if written else None


def condition_card(ctx):
    grouped, notes = observation_rows(ctx)
    facts, conflicts, daily_changed, daily_known = [], [], defaultdict(set), defaultdict(set)
    unknown = 0
    observation_grid = []
    for (key, label), records in grouped.items():
        observed_states = defaultdict(set)
        for record, state in records:
            date = ctx.day(record)
            if ctx.start <= date <= ctx.end:
                observed_states[date.isoformat()].add(state)
        if observed_states:
            observation_grid.append({"key": key, "label": label, "days": {
                date: ("conflict" if {"usual", "different"} <= states else
                       "different" if "different" in states else "usual" if "usual" in states else "unknown")
                for date, states in sorted(observed_states.items())}})
        days = defaultdict(list)
        for a, condition in records:
            if condition not in ("usual", "different"):
                unknown += ctx.in_periods(ctx.day(a))
                continue
            days[ctx.day(a)].append((a, condition))
        points = []
        for day, values in sorted(days.items()):
            conditions = {state for _, state in values}
            ids = [str(a.pk) for a, _ in values]
            if conditions == {"usual", "different"} and ctx.in_periods(day):
                conflicts += ids
            changed = "different" in conditions
            daily_known[day].update(ids)
            if changed:
                daily_changed[day].update(ids)
            points.append({"date": day, "value": Decimal(100 if changed else 0), "ids": ids,
                           "scope": {key}, "sources": {"observed"}})
        if not points:
            continue
        fact = make_fact(ctx, key, label + " 변화 일수 비율", "%", points,
                         family="condition", modules={key.split(":", 1)[0]}, basis="상태를 확인한 날짜 중 변화가 기록된 날짜")
        facts.append(fact)
    changed_dates = [d for d in daily_changed if ctx.start <= d <= ctx.end]
    known_dates = [d for d in daily_known if ctx.start <= d <= ctx.end]
    recent_notes = [a for a in notes if ctx.start <= ctx.day(a) <= ctx.end]
    signals = body_signals(ctx)
    # The details and source links must cover the measurements in the overview tiles.
    supplemental = [f for f in signals if f["family"] in ("signal", "water") and f["ids"]]
    supplemental.extend(f for f in ctx.facts if f["family"] == "environment")
    ids = unique(i for f in facts + supplemental for i in f["ids"]) + [str(a.pk) for a in notes]
    if changed_dates:
        value_text, unit, state = str(len(changed_dates)), "일", "partial" if conflicts else "ready"
        summary = f"상태를 확인한 {len(known_dates)}일 중 {len(changed_dates)}일은 평소와 달랐어요."
    elif known_dates:
        value_text, unit, state = "0", "일", "unchanged"
        summary = f"상태를 확인한 {len(known_dates)}일 모두 평소와 같았어요."
    elif recent_notes:
        value_text, unit, state = str(len(recent_notes)), "건", "partial"
        summary = "직접 남긴 메모와 털갈이 기록을 날짜순으로 보여 드려요."
    elif any(f["family"] == "water" and f["recent"]["days"] for f in supplemental):
        value_text, unit, state = "—", "", "partial"
        summary = "음수량은 측정한 날의 하루 평균이에요."
    elif any(f["family"] == "environment" for f in supplemental):
        value_text, unit, state = "관련 기록", "", "partial"
        summary = "사육 환경 측정 기록이 있어요."
    else:
        value_text, unit, state = "—", "", "insufficient"
        summary = "상태를 확인한 기록이 없어요."
    events = [{"date": ctx.day(a).isoformat(), "label": str(a.payload.get("detail") or a.note or MODULES[a.module].name)[:180],
               "ids": [str(a.pk)], "module": a.module} for a in recent_notes]
    series = [point(day, len({ctx.by_id[i].module + ":" + str(ctx.by_id[i].payload.get("category") or ctx.by_id[i].payload.get("kind")) for i in daily_changed.get(day, ())}),
                    sorted(ids_for_day), group="observations", unit="종류") for day, ids_for_day in sorted(daily_known.items())]
    change = "같은 날 기록이 엇갈림" if conflicts else "여러 날 변화 있음" if len(changed_dates) >= 2 else "직접 확인"
    shifts = [f for f in facts if f["direction"] in ("increase", "decrease")]
    if shifts and not conflicts and not ctx.screen:
        change = "변화 비율 달라짐"
        summary += " " + " · ".join(f["label"] + (" 증가" if f["direction"] == "increase" else " 감소") for f in shifts[:2]) + "."
    out = ctx.card("condition", "몸 상태", ids=ids, series=series, breakdown=[fact_breakdown(f) for f in (supplemental if ctx.screen else facts + supplemental)],
                   state=state, value_text=value_text, raw_value=int(value_text) if unit in ("건", "일") else None, unit=unit, change=change, summary=summary, kind="timeline",
                   facts=facts + supplemental, events=events, modules={ctx.by_id[i].module for i in ids})
    if ctx.screen and known_dates:
        out["changed_days"] = f"{len(changed_dates)}일/{len(known_dates)}일"
        out["value"] = out["changed_days"]
        out["raw_value"], out["unit"] = None, ""
        out["summary"] = ""
    out["observation_grid"] = observation_grid
    out["signals"] = [{"key": f["key"], "label": f["label"], "unit": f["unit"], "basis": f["basis"],
                       "recent": float(f["recent"]["value"]) if f["recent"]["value"] is not None else None,
                       "before": float(f["before"]["value"]) if f["before"]["value"] is not None else None,
                       "recent_days": f["recent"]["days"], "comparable": f["comparable"], "evidence_ids": f["ids"]}
                      for f in signals]
    out["latest_note"] = latest_note(ctx)
    out["chart"]["unit"] = "종류"
    out["chart"]["label"] = "날짜별 평소와 다른 항목 수"
    out["coverage"].update(unknown_records=unknown, observed_days=len(known_dates), conflict_records=len(set(conflicts)))
    out["changes"] = ["conflict"] if conflicts else unique((["repeated"] if len(changed_dates) >= 2 else []) +
        [f["direction"] for f in shifts]) or (["observation"] if ids else ["insufficient"])
    if conflicts:
        ctx.suggest("review_observation", "같은 날 같은 항목의 관찰이 서로 달라요. 기록 시각과 내용을 확인해 보세요.", conflicts, ("condition", "care"), kind="conflict", priority=0)
    elif len(changed_dates) >= 2:
        repeated_ids = unique(i for day in changed_dates for i in daily_changed[day])
        ctx.suggest("review_observation", "평소와 다른 관찰이 여러 날 있어요. 그날의 급여·활동 기록과 함께 살펴보세요.",
                    repeated_ids, ("condition", "care"), priority=3)
    return out


def event_kind(a):
    p = a.payload
    kind = p.get("event_kind") or p.get("change_kind") or p.get("_event_kind") or p.get("category")
    if a.module == "reproduction":
        kind = p.get("kind")
    if a.module in ("observation", "reproduction") and kind in EVENT_KINDS:
        return kind
    if a.module == "medication":
        return "medication" if p.get("result") == "given" else None
    if a.module == "water" and p.get("kind") in ("replace", "refill"):
        return "water"
    if logical_module(a.module) in ("veterinary", "hygiene", "cleaning"):
        return logical_module(a.module)
    return None


def care_card(ctx):
    events = [(a, event_kind(a)) for a in ctx.actual_window if ctx.start <= ctx.day(a) <= ctx.end]
    events = [(a, k) for a, k in events if k]
    event_ids_by_day = defaultdict(list)
    for activity, _ in events:
        event_ids_by_day[ctx.day(activity)].append(str(activity.pk))
    ids = [str(a.pk) for a, _ in events]
    timeline = [{"date": ctx.day(a).isoformat(), "label": str(a.payload.get("routine_title") or a.payload.get("detail") or a.note or MODULES[a.module].name)[:150],
                 "kind": k, "ids": [str(a.pk)], "module": a.module} for a, k in events]
    if not events:
        return ctx.card("care", "병원·관리 이력", summary="기록된 병원·관리 이력이 없어요.", kind="timeline")
    order = {"food_change": 0, "environment_change": 0, "care_change": 0, "growth": 0,
             "veterinary": 1, "medication": 2, "hygiene": 3, "cleaning": 3, "water": 4}
    selected, kind = min(events, key=lambda x: (order[x[1]], -x[0].occurred_at.timestamp()))
    event_day = ctx.day(selected)
    span = min(ctx.length, (ctx.end - event_day).days)
    related = {
        "food_change": {"provided", "consumed", "condition"},
        "environment_change": {"water", "rest", "condition", "environment"},
        "care_change": {"provided", "consumed", "activity", "rest", "condition"},
        "growth": {"provided", "consumed", "activity", "condition"},
        "veterinary": {"consumed", "activity", "condition"},
        "medication": {"consumed", "condition"},
        "hygiene": {"condition"},
        "water": set(),
        "cleaning": set(),  # No common location ID: do not invent that link.
    }[kind]
    paired = []
    if span >= 1:
        for f in ctx.facts:
            if f["family"] not in related or "automatic" in f["key"]:
                continue
            if kind == "hygiene" and f["key"] != "observation:skin":
                continue
            if kind == "food_change" and f["family"] == "condition" and not (f["key"].startswith("toilet:") or f["key"] == "observation:appetite"):
                continue
            before = period_data(f["points"], event_day - timedelta(days=span), event_day - timedelta(days=1))
            after = period_data(f["points"], event_day + timedelta(days=1), event_day + timedelta(days=span))
            if before["value"] is None and after["value"] is None:
                continue
            comparable = before["value"] is not None and after["value"] is not None and before["scope"] == after["scope"] and before["sources"] == after["sources"]
            pair = {**f, "before": before, "recent": after, "ids": unique(before["ids"] + after["ids"]),
                    "comparable": comparable, "sufficient": comparable and min(before["days"], after["days"]) >= 2 and not f["missing"],
                    "direction": direction(before["value"], after["value"], f["unit"]) if comparable else "insufficient",
                    "reason": "전후 비교 기록이 부족해요" if not comparable else "", "basis": f"해당 날짜 제외 전후 {span}일 평균"}
            paired.append(pair)
    paired.sort(key=lambda f: (f["direction"] in ("insufficient", "unchanged"), f["key"]))
    displayed = [f for f in paired if not ctx.screen or f["family"] != "condition"]
    usable = [f for f in displayed if f["comparable"]]
    if usable:
        changed = [f for f in usable if f["direction"] != "unchanged"]
        summary = f"{event_day.strftime('%m.%d')} 전후 " + (" · ".join(f["label"] + (" 증가" if f["direction"] == "increase" else " 감소") for f in changed[:2]) if changed else "비교 가능한 값은 비슷해요") + "."
        state, change = "ready" if all(f["sufficient"] for f in usable) else "partial", "전후 변화" if changed else "전후 값 유지"
    else:
        summary = f"{event_day.strftime('%m.%d')} 기록이 있어요. 전후 비교 기록이 부족해요."
        state, change = "partial", "주요 이력"
    for f in paired:
        ids += f["ids"]
    out = ctx.card("care", "병원·관리 이력", ids=ids,
                   series=[point(day, len(day_ids), day_ids, group="care", unit="건")
                           for day, day_ids in sorted(event_ids_by_day.items())],
                   breakdown=[fact_breakdown(f) for f in displayed[:4]], state=state, value_text=str(len(events)), raw_value=len(events), unit="건",
                   change=change, summary=summary, kind="timeline", facts=paired, events=timeline,
                   modules={a.module for a, _ in events})
    out["event"] = {"id": str(selected.pk), "kind": kind, "date": event_day.isoformat(), "window_days": span}
    out["changes"] = unique(f["direction"] for f in usable) or ["insufficient"]
    out["coverage"]["overlapping_events"] = sum(event_day - timedelta(days=span) <= ctx.day(a) <= event_day + timedelta(days=span) and a.pk != selected.pk for a, _ in events)
    repeated_after = [f for f in paired if f["comparable"] and f["family"] == "condition" and f["sufficient"] and f["direction"] == "increase"
                      and sum(p["value"] > 0 for p in f["recent"]["points"]) >= 2]
    if repeated_after:
        ctx.suggest("review_observation", f"{event_day.strftime('%m.%d')} 이후 평소와 다른 상태가 여러 날 이어졌어요. 당시 관리 기록과 함께 살펴보세요.",
                    [str(selected.pk)] + [i for f in repeated_after for i in f["ids"]], ("care", "condition"), priority=2)
    return out


def integrated_advice(ctx, cards):
    # Different cards may use the same signal. Actions, not cards, own advice.
    # Ordering is a fixed interaction priority, not a health/risk score.
    merged = []
    for item in sorted(ctx.advice, key=lambda a: (a["priority"], a["key"])):
        same = next((a for a in merged if a["action_key"] == item["action_key"] or
                     (a["text"] == item["text"] and a["kind"] == item["kind"])), None)
        if same:
            same["evidence_ids"] = unique(same["evidence_ids"] + item["evidence_ids"])
            same["card_keys"] = unique(same["card_keys"] + item["card_keys"])
            same["evidence"] = ctx.evidence(same["evidence_ids"])
        else:
            merged.append(dict(item))
    selected, actions, evidence_sets = [], set(), []
    for item in merged:
        ids = frozenset(item["evidence_ids"])
        if item["action_key"] in actions or any(ids <= old for old in evidence_sets):
            continue
        actions.add(item["action_key"])
        evidence_sets.append(ids)
        selected.append({k: v for k, v in item.items() if k != "priority"})
        if len(selected) == 2:
            break
    return selected


def build_integrated(member, report, *, records=None, now=None):
    """Refresh membership and filter supplied or stored history before combining modules."""
    now = now or timezone.now()
    member = services.read_member(member)
    room = member.room
    allowed = set(services.visible_modules(member))
    enabled = {setting.key for setting in services.read_module_settings(room)
               if setting.enabled and setting.key in allowed and setting.key in SELECTABLE_MODULES}
    _, upper = bounds(room, report["start"], report["end"])
    if records is None:
        records = Activity.objects.filter(room=room, module__in=allowed, voided=False, status="done",
                                          occurred_at__lt=upper, occurred_at__lte=now)
    rows = filter_rows(member, eligible(records, room.pk, allowed, now))
    return _integrate_visible_rows(member, {**report, "enabled": enabled.intersection(report["enabled"])}, rows, now)


def _integrate_visible_rows(member, report, rows, now, *, weight_benchmarks=None, screen=False):
    """Consume the same authorized, deduplicated, chronological rows as the full report."""
    enabled = report["enabled"]
    _, upper = bounds(member.room, report["start"], report["end"])
    visible = [row for row in rows if logical_module(row.module) in enabled and row.occurred_at < upper]
    ctx = Context(member, report, visible, now, screen=screen)
    quantitative_facts(ctx)
    weight = weight_card(ctx, weight_benchmarks)
    balance = balance_card(ctx)
    pattern = timing_card(ctx)
    condition = condition_card(ctx)
    care = care_card(ctx)
    cards = [weight, balance, pattern, condition, care]
    advice = integrated_advice(ctx, cards)
    evidence_ids = unique(i for card in cards for i in card["evidence_ids"])
    return {"cards": cards, "advice": advice, "version": 1,
            "period": {"start": ctx.start.isoformat(), "end": ctx.end.isoformat(),
                       "previous_start": ctx.previous_start.isoformat(), "previous_end": ctx.previous_end.isoformat(), "days": ctx.days,
                       "current_name": ctx.current_name, "previous_name": ctx.previous_name},
            "coverage": {"modules": sorted(enabled), "records": len(ctx.actual_window),
                         "automatic_records": sum(source(a) == "automatic" for a in ctx.window),
                         "observed_days": len({ctx.day(a) for a in ctx.actual_window if ctx.start <= ctx.day(a) <= ctx.end}),
                         "basis": "기록된 범위 안의 비교", "room_revision": member.room.revision},
            "evidence_ids": evidence_ids}
