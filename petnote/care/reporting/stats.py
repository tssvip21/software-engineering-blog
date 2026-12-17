"""Statistics never treat absent measurements as zero or sum incompatible units."""
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta
from datetime import timezone as dt_timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from dateutil.relativedelta import relativedelta
from django.db.models import Q, Subquery
from django.utils import timezone

from .observations import completed_interval, measured_water_ml, offered_quantities, walk_distance_km
from ..models import Activity, Reference, RoutineRun
from ..modules import MODULES, UNIT_LABELS, compact, decimal, stat_text
from ..services import local_date, visible_modules

ZERO = Decimal(0)


def is_automatic(activity):
    return (activity.payload.get("_provenance") or {}).get("source") == "automatic"


def bounds(room, start, end):
    tz = ZoneInfo(room.timezone)
    return datetime.combine(start, time.min, tz), datetime.combine(end + timedelta(days=1), time.min, tz)


def dates(start, end):
    for offset in range((end - start).days + 1):
        yield start + timedelta(days=offset)


def label_choice(module, field, value):
    spec = next((x for x in MODULES[module].fields if x.key == field), None)
    return dict(spec.choices).get(str(value), value) if spec else value


def metric(label, value, unit="", note=""):
    if isinstance(value, (int, float, Decimal)):
        # Money keeps its cents; other computed numbers show one decimal.
        shown = compact(value) if unit in ("KRW", "USD", "EUR", "JPY", "CNY", "원", "엔") else stat_text(value)
    else:
        shown = value if value is not None else "미기록"
    return {"label": label, "value": shown, "unit": unit if value is not None else "", "note": note,
            "_raw_value": value, "_source_unit": unit}


def chart(title, unit, mapping, start, end, kind="bar"):
    days = list(dates(start, end))
    values = [decimal(mapping.get(d)) for d in days]
    present = [v for v in values if v is not None]
    minimum = min(present) if present and kind == "line" else min([ZERO] + present)
    maximum = max(present) if present else Decimal(1)
    if maximum == minimum:
        margin = max(abs(maximum) * Decimal("0.05"), Decimal(1))
        minimum = minimum - margin if kind == "line" else min(minimum, ZERO)
        maximum += margin
    width, height = Decimal(700), Decimal(176)
    point_rows, segments, segment = [], [], []
    for index, (day, value) in enumerate(zip(days, values)):
        x = Decimal(16) + Decimal(index + Decimal("0.5")) * width / len(days)
        if value is None:
            if segment:
                segments.append(" ".join(segment)); segment = []
            point_rows.append({"date": day, "label": day.strftime("%m.%d"), "value": None, "x": compact(x)})
            continue
        y = Decimal(14) + height - (value - minimum) / (maximum - minimum) * height
        baseline = Decimal(14) + height - (ZERO - minimum) / (maximum - minimum) * height
        baseline = max(Decimal(14), min(Decimal(190), baseline))
        point_rows.append({"date": day, "label": day.strftime("%m.%d"), "value": compact(value), "_raw_value": value, "x": compact(x), "y": compact(y),
                           "bar_x": compact(x - min(Decimal(12), width / len(days) * Decimal("0.32"))),
                           "bar_y": compact(min(y, baseline)), "bar_height": compact(max(Decimal("0.5"), abs(baseline - y))),
                           "bar_width": compact(min(Decimal(24), width / len(days) * Decimal("0.64")))})
        segment.append(f"{compact(x)},{compact(y)}")
    if segment:
        segments.append(" ".join(segment))
    return {"title": title, "unit": unit, "kind": kind, "points": point_rows, "segments": segments,
            "min": compact(minimum), "max": compact(maximum), "_raw_min": minimum, "_raw_max": maximum, "has_data": bool(present), "start": start, "end": end}


def union_seconds(intervals):
    merged = []
    for start, end in sorted(intervals):
        if end <= start:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return sum((Decimal(str(end - start)) for start, end in merged), ZERO)


def get_statistics(room, module, start, end, all_records=None, *, member=None, include_evidence=False, now=None, for_tile=False, screen=False):
    live_tile = for_tile and now is None
    now = now or timezone.now()
    tz = ZoneInfo(room.timezone)
    lower, upper = bounds(room, start, end)
    if all_records is None:
        query = Activity.objects.filter(room=room, module=module, voided=False, occurred_at__lt=upper)
        # These summaries depend only on events inside the requested period.
        # Last-known measurements, interval overlap and stock balances retain
        # their complete history below.
        if module in ("meal", "treat", "water", "drink", "toilet", "walk", "play", "training",
                      "medication", "observation", "environment", "reproduction", "expense"):
            query = query.filter(occurred_at__gte=lower)
        elif module == "weight":
            from .history import latest_weight_rows, recover_legacy_measurements
            weight_query = query
            latest, scored = latest_weight_rows(weight_query, now)
            query = query.filter(Q(occurred_at__gte=lower) | Q(pk=Subquery(latest)) | Q(pk=Subquery(scored)))
        elif module == "sleep":
            from .history import possible_older_interval
            query = query.filter(possible_older_interval(lower))
        elif module == "inventory":
            # Historical balances are calculated below from the stock ledger.
            query = query.filter(occurred_at__gte=lower)
        all_records = list(query.order_by("occurred_at", "created_at", "id"))
        if module == "weight":
            recovered = recover_legacy_measurements(all_records, weight_query, now, upper)
            if recovered:
                from .module_reports import chronology
                all_records = sorted(all_records + recovered, key=chronology)
    else:
        all_records = [a for a in all_records if a.module == module and not a.voided and a.occurred_at < upper]
        all_records.sort(key=lambda a: (a.occurred_at, a.created_at, str(a.pk)))
    all_records = [a for a in all_records if a.room_id == room.pk and (a.status == "planned" or a.occurred_at <= now)]
    if member is not None:
        from care.inventory.supplies import filter_rows
        all_records = filter_rows(member, all_records)
    automatic = [a for a in all_records if is_automatic(a) and a.status == "done"
                 and lower <= a.occurred_at < upper]
    # Scheduled generated values are bookkeeping settings, not measured values
    # or human confirmation. Keep their source visible without mixing the axes.
    observed_records = [a for a in all_records if not is_automatic(a)]
    completed = [a for a in observed_records if a.status == "done" and (not a.ended_at or a.ended_at <= now)]
    rows = [a for a in completed if lower <= a.occurred_at < upper]
    day_of = lambda a: a.occurred_at.astimezone(tz).date()
    count_daily = Counter(day_of(a) for a in rows)
    stats = {"key": module, "spec": MODULES[module], "count": len(rows), "has_data": bool(rows), "metrics": [], "breakdown": [], "charts": [],
             "notes": [], "primary": "미기록", "primary_unit": "", "primary_label": "기간 내 완료 기록", "reference": None,
             "reference_note": "기록한 내용과 완료 이력이에요.",
             "automatic_count": len(automatic), "automatic_summary": []}
    if include_evidence:
        period_rows = sorted(rows + automatic, key=lambda row: (row.occurred_at, row.created_at, str(row.pk)))
        stats["evidence"] = [{"id": str(a.pk), "date": day_of(a).isoformat(), "module": a.module,
                              "occurred_at": a.occurred_at.astimezone(tz).isoformat(),
                              "source": "automatic" if is_automatic(a) else "observed"} for a in period_rows]
    def add_chart(title, unit, values, kind="bar"):
        if not for_tile:
            stats["charts"].append(chart(title, unit, values, start, end, kind))

    def add(key, label, value, unit="", note="", **dimensions):
        item = {"key": key, **metric(label, value, unit, note)}
        if dimensions:
            item["dimensions"] = dimensions
        stats["metrics"].append(item)

    def primary(value, unit=""):
        stats["_primary_value"] = value
        stats["primary"] = stat_text(value) if isinstance(value, (Decimal, int, float)) else str(value)
        stats["primary_unit"] = unit
    def groups(field, title=None):
        c = Counter(a.payload.get(field, "미입력") for a in rows)
        for key, value in c.most_common():
            stats["breakdown"].append({"label": str(label_choice(module, field, key)), "value": compact(value), "unit": "회", "dimensions": {field: key}})
    def series_from_payload(field, unit, title, multiplier=None):
        if for_tile:
            return
        mapping = defaultdict(lambda: ZERO)
        for a in rows:
            value = decimal(a.payload.get(field))
            if value is not None:
                mapping[day_of(a)] += value * (multiplier(a) if multiplier else 1)
        add_chart(title, unit, mapping)
    if rows:
        primary(len(rows), "회")
    add("completed_records", "완료 기록", len(rows) if rows else None, "건")
    if automatic:
        add("automatic_records", "자동 기록 · 확인 전", len(automatic), "건", "자동 기록은 실제 기록 합계에 넣지 않아요.")
        if module in ("meal", "treat"):
            for unit, name, n in offered_quantities(automatic):
                label = "자동 기록 급여량" + (" · " + name if name else "")
                add("automatic_offered_quantity", label, n, UNIT_LABELS.get(unit, unit), "루틴에 저장된 급여량", product=name)
                stats["automatic_summary"].append({"label": label, "value": stat_text(n), "unit": UNIT_LABELS.get(unit, unit)})
        stats["notes"].append("자동 기록은 직접 확인하기 전까지 그래프에 넣지 않아요.")
    if module in ("meal", "treat"):
        # Use the same quantity and product snapshot as the daily and period reports.
        from .module_reports import mass_amount
        grams = [g for row in rows if (g := mass_amount(row)) is not None]
        if grams:
            primary(sum(grams, ZERO), "g")
            stats["primary_label"] = "급여량 합계"
            if len(grams) < len(rows):
                stats["primary_label"] += f" · 무게 미확인 {len(rows) - len(grams)}건"
        elif rows:
            stats["primary_label"] = "급여 기록 · 무게 미확인"
        if for_tile:
            return stats
        if screen:
            for unit, name, amount in offered_quantities(rows):
                add("offered_quantity", "급여량 합계" + (" · " + name if name else ""), amount, UNIT_LABELS.get(unit, unit), product=name)
            daily = defaultdict(lambda: ZERO)
            for row in rows:
                grams = mass_amount(row)
                if grams is not None:
                    daily[day_of(row)] += grams
            if daily:
                add_chart("날짜별 급여량", "g", daily)
            for name, count in Counter(a.payload.get("food_name", "이름 없음") for a in rows).most_common():
                stats["breakdown"].append({"label": name, "value": str(count), "unit": "회"})
            from .display_values import decorate_stats
            return decorate_stats(stats)
        known = [a for a in rows if a.nutrition.get("kcal") is not None]
        kcal = sum((decimal(a.nutrition["kcal"]) for a in known), ZERO)
        missing = len(rows) - len(known)
        bases = {a.nutrition.get("basis") for a in known}
        if known and len(bases) == 1 and bases <= {"consumed", "provided"}:
            stats["nutrition_basis"] = next(iter(bases))
            energy_label = "섭취 열량" if "consumed" in bases else "급여 기준 예상 열량"
            add("known_energy", "확인된 열량", kcal, "kcal", energy_label + (f" · 열량 모름 {missing}건" if missing else ""))
        elif known:
            stats["nutrition_basis"] = "mixed"
        else:
            add("known_energy", "확인된 열량", None, "kcal", "제품 정보나 양을 몰라 계산하지 않았어요.")
        provided = Counter(a.nutrition.get("basis", "provided") for a in rows)
        for basis, label in (("consumed", "섭취 열량"), ("provided", "급여 기준 예상 열량")):
            selected = [a for a in known if a.nutrition.get("basis") == basis]
            add("energy_by_basis", label, sum((decimal(a.nutrition["kcal"]) for a in selected), ZERO) if selected else None, "kcal", "해당 기준의 기록만 합산", basis=basis)
        add("consumed_basis_records", "섭취량 기록", provided["consumed"] if rows else None, "건")
        add("offered_basis_records", "급여량 기준 기록", provided["provided"] if rows else None, "건")
        for unit, name, amount in offered_quantities(rows):
            add("offered_quantity", "급여량 합계" + (" · " + name if name else ""), amount, UNIT_LABELS.get(unit, unit), product=name)
        if rows:
            add("missing_quantity", "양 없음", sum(a.payload.get("quantity") is None for a in rows), "건", "양을 모르는 기록은 열량 계산에서 빠져요.")
        for nutrient, label in (("protein", "단백질"), ("fat", "지방")):
            nutrient_groups = defaultdict(lambda: ZERO)
            for a in rows:
                detail = a.nutrition.get("nutrients", {}).get(nutrient)
                if detail:
                    nutrient_groups[(a.nutrition.get("basis", "unknown"), detail["kind"])] += decimal(detail["grams"])
            for (basis, kind), amount in nutrient_groups.items():
                prefix = {"min": "최소 보증값", "max": "최대 보증값", "exact": "표시값"}[kind]
                basis_label = "섭취량 기준" if basis == "consumed" else "급여량 예상" if basis == "provided" else "기준 모름"
                add("nutrient_grams", label + " · " + basis_label, amount, "g", prefix + "끼리 합산",
                    nutrient=nutrient, basis=basis, bound=kind)
        for basis, label in (("consumed", "섭취 열량"), ("provided", "급여 기준 예상 열량")):
            daily = defaultdict(lambda: ZERO)
            for a in known:
                if a.nutrition.get("basis") == basis:
                    daily[day_of(a)] += decimal(a.nutrition["kcal"])
            if daily:
                add_chart(label + " · 해당 기준 기록 합계", "kcal", daily)
        if not known:
            add_chart("열량 정보가 있는 기록", "kcal", {})
        for name, count in Counter(a.payload.get("food_name", "이름 없음") for a in rows).most_common():
            stats["breakdown"].append({"label": name, "value": str(count), "unit": "회"})
        stats["notes"].append("먹은 양을 모르면 준 양으로 열량을 예상해요.")
        if provided["consumed"] and provided["provided"]:
            stats["notes"].append("먹은 양 기준과 준 양 기준 열량은 따로 보여 드려요.")
    elif module == "drink":
        daily = defaultdict(lambda: ZERO)
        for row in rows:
            ml = measured_water_ml(row)
            if ml is not None:
                daily[day_of(row)] += ml
        total = sum(daily.values(), ZERO) if daily else None
        add("measured_water", "음수량", total, "ml")
        if daily:
            primary(total, "ml")
            stats["primary_label"] = "음수량"
        add_chart("음수량", "ml", daily)
    elif module == "water":
        kinds = Counter(a.payload.get("kind") for a in rows)
        add("water_replacements", "물 교체", kinds["replace"] if rows else None, "회")
        add("water_refills", "물 보충", kinds["refill"] if rows else None, "회")
        groups("kind")
    elif module == "toilet":
        for key, label in (("stool", "대변"), ("urine", "소변")):
            add("toilet_events", label, sum(a.payload["kind"] == key for a in rows) if rows else None, "회", kind=key)
        add("different_observations", "평소와 다름", sum(a.payload["condition"] == "different" for a in rows) if rows else None, "건")
        groups("condition")
    elif module in ("walk", "play", "training"):
        timed = [a for a in rows if a.payload.get("minutes") is not None]
        minutes = sum((decimal(a.payload["minutes"]) for a in timed), ZERO)
        add("activity_minutes", MODULES[module].name + " 시간", minutes if timed else None, "분", f"시간을 입력한 {len(timed)}건만 합산")
        if timed:
            primary(minutes, "분")
            stats["primary_label"] = MODULES[module].name + " 시간 합계"
        elif rows:
            primary("시간 없음")
        add("mean_activity_minutes", "회당 평균 시간", minutes / len(timed) if timed else None, "분", "시간을 입력한 기록 기준")
        if rows:
            add("missing_duration", "시간 없음", len(rows) - len(timed), "건")
        series_from_payload("minutes", "분", "날짜별 " + MODULES[module].name + " 시간")
        if module == "walk":
            distances = defaultdict(lambda: ZERO)
            missing = 0
            for row in rows:
                km = walk_distance_km(row)
                if km is None:
                    missing += 1
                else:
                    distances[day_of(row)] += km
            add("known_walk_distance", "산책 거리", sum(distances.values(), ZERO) if distances else None,
                "km", f"거리 없음·단위 모름·GPS 끊김 {missing}건")
            add_chart("날짜별 산책 거리", "km", distances)
        elif module == "play":
            groups("kind")
            stats["notes"].append("놀이 반응은 보호자가 보고 남긴 내용이에요. 시간 기록과 함께 봐 주세요.")
        else:
            tracked = [a for a in rows if a.payload.get("attempts") is not None and a.payload.get("successes") is not None]
            attempts = sum((decimal(a.payload["attempts"]) for a in tracked), ZERO)
            successes = sum((decimal(a.payload["successes"]) for a in tracked), ZERO)
            if not screen:
                add("training_attempts", "훈련 시도 횟수", attempts if tracked else None, "회")
                add("training_success_percent", "훈련 성공률", successes / attempts * 100 if attempts else None, "%", "시도 횟수로 가중한 성공률")
            groups("skill")
            by_skill = defaultdict(list)
            for a in tracked:
                by_skill[a.payload.get("skill") or "항목 없음"].append(a)
            for skill, records in by_skill.items():
                tried = sum((decimal(a.payload["attempts"]) for a in records), ZERO)
                succeeded = sum((decimal(a.payload["successes"]) for a in records), ZERO)
                entry = {"label": skill + " · 시도/성공", "value": compact(tried) + "/" + compact(succeeded),
                         "unit": "" if screen else "회",
                         "dimensions": {"skill": skill, "successes": int(succeeded), "attempts": int(tried)}}
                if not screen:
                    entry["_ratio"] = succeeded / tried * 100 if tried else None
                    entry["note"] = compact(entry["_ratio"]) + "%" if tried else "시도 없음"
                stats["breakdown"].append(entry)
            stats["notes"].append("훈련 항목마다 난이도가 달라요. 항목별로 함께 봐 주세요.")
    elif module == "weight":
        from .module_reports import body_condition_score, weight_kg
        measured = [(row, kg) for row in completed if (kg := weight_kg(row)) is not None]
        period_weights = [(row, kg) for row, kg in measured if lower <= row.occurred_at < upper]
        if measured:
            latest, kg = measured[-1]
            stats["has_data"] = True
            primary(kg, "kg")
            stats["primary_label"] = "최근 체중"
            add("last_weight", "최근 체중", kg, "kg", latest.occurred_at.astimezone(tz).strftime("%Y.%m.%d %H:%M"))
            stats["measurement_date"] = day_of(latest)
            if day_of(latest) < start:
                stats["notes"].append("이 기간에는 새 측정이 없어 마지막 측정값을 보여 드려요.")
        daily = {day_of(row): kg for row, kg in period_weights}
        add_chart("체중 추이 (같은 날 마지막 측정)", "kg", daily, "line")
        if len(period_weights) >= 2:
            add("weight_endpoint_change", "기간 내 첫·마지막 측정 차이", period_weights[-1][1] - period_weights[0][1], "kg")
        scored = [(row, score) for row in completed if (score := body_condition_score(row)) is not None]
        ref = Reference.objects.filter(species=room.species, module="weight", metric="bcs", size__in=("", room.size)).order_by("-size").first() if scored else None
        if scored and ref:
            latest_bcs, value = scored[-1]
            position = "참고 범위 안" if ref.low <= value <= ref.high else "참고 범위보다 낮음" if value < ref.low else "참고 범위보다 높음"
            stats["reference"] = {"title": ref.label, "value": compact(value), "unit": ref.unit,
                                  "range": compact(ref.low) if ref.low == ref.high else compact(ref.low) + "–" + compact(ref.high),
                                  "position": position, "source": ref.source_name, "url": ref.source_url, "conditions": ref.conditions,
                                  "date": day_of(latest_bcs), "assessor": label_choice(module, "bcs_by", latest_bcs.payload.get("bcs_by"))}
        stats["reference_note"] = "체형은 체중보다 체형 점수(BCS)로 판단해요."
        stats["notes"].append("측정할 때마다 체중을 비교해요.")
    elif module in ("hygiene", "grooming", "cleaning"):
        field = "target" if module == "cleaning" else "task"
        groups(field)
        last_by_type = {}
        for a in completed:
            last_by_type[a.payload[field]] = a
        for kind, a in last_by_type.items():
            add("latest_care", str(label_choice(module, field, kind)) + " 최근 관리",
                a.occurred_at.astimezone(tz).strftime("%m.%d"), "", "마지막 완료 기록",
                kind=kind, date=day_of(a).isoformat(), record_id=str(a.pk))
            if a.payload.get("next_date"):
                stats["notes"].append(str(label_choice(module, field, kind)) + " 다음 예정: " + a.payload["next_date"])
    elif module == "medication":
        given = [a for a in rows if a.payload["result"] == "given"]
        add("given_records", "투약 완료", len(given) if rows else None, "회")
        if rows:
            primary(len(given), "회")
        stats["primary_label"] = "실제로 투약한 횟수"
        add("skipped_records", "미투약", len(rows) - len(given) if rows else None, "회")
        per_medicine = Counter((a.payload.get("routine_title") or a.payload.get("medicine") or "이름 없는 이전 기록", a.payload.get("unit") or "") for a in given)
        for (name, unit), count in per_medicine.items():
            stats["breakdown"].append({"label": name + (" · " + UNIT_LABELS.get(unit, unit) if unit else " · 알림 완료"), "value": str(count), "unit": "회"})
        add_chart("날짜별 실제 투약 횟수", "회", Counter(day_of(a) for a in given))
        stats["notes"].append("실제로 투약한 기록만 셌어요.")
    elif module == "observation":
        add("different_observations", "평소와 다름", sum(a.payload["condition"] == "different" for a in rows) if rows else None, "건")
        groups("category")
        stats["notes"].append("보호자가 남긴 상태 기록을 모았어요.")
    elif module == "veterinary":
        groups("kind")
        if completed:
            add("latest_visit", "최근 진료·접종", completed[-1].occurred_at.astimezone(tz).strftime("%Y.%m.%d"))
        stats["notes"].append("다녀온 기록만 셌어요.")
    elif module == "sleep":
        intervals = []
        for a in completed:
            interval = completed_interval(a, now)
            if interval is None:
                continue
            begin, finish = interval
            clipped = max(begin, lower.timestamp()), min(finish, upper.timestamp())
            if clipped[1] > clipped[0]:
                intervals.append(clipped)
        observed = union_seconds(intervals) / 60
        if intervals:
            stats["has_data"] = True
            primary(observed, "분")
            stats["primary_label"] = "휴식 시간"
        add("observed_minutes", "휴식 시간", observed if intervals else None, "분", "서로 겹치는 구간은 한 번만 계산")
        if intervals and not for_tile:
            daily = {}
            for day in dates(start, end):
                a, b = bounds(room, day, day)
                pieces = [(max(x, a.timestamp()), min(y, b.timestamp())) for x, y in intervals if y > a.timestamp() and x < b.timestamp()]
                if pieces:
                    daily[day] = union_seconds(pieces) / 60
            add_chart("휴식 시간", "분", daily)
        confirmations = [a for a in rows if a.payload.get("_entry_kind") == "schedule"]
        if confirmations:
            add("confirmed_reminders", "휴식 알림 확인", len(confirmations), "건", "실제 휴식 시간으로 계산하지 않아요")
            if not intervals:
                primary(len(confirmations), "건")
                stats["primary_label"] = "알림 확인만 함"
        stats["notes"].append("직접 확인한 시간만 모았어요.")
    elif module == "environment":
        dimensions = defaultdict(list)
        for a in rows:
            p = a.payload
            value = decimal(p["value"])
            unit = p["unit"]
            if p["metric"] == "temperature" and unit == "F":
                value = (value - 32) * Decimal(5) / 9
                unit = "C"
            dimensions[(p["metric"], p.get("location", "기본 공간"), unit)].append((a, value))
        for (kind, location, unit), readings in dimensions.items():
            name = str(label_choice(module, "metric", kind)) + " · " + location
            values = [v for _, v in readings]
            mean = sum(values, ZERO) / len(values)
            stats["breakdown"].append({"label": name, "value": f"최근 {compact(values[-1])} · 평균 {stat_text(mean)} · 최소 {compact(min(values))} · 최대 {compact(max(values))}", "_parts": [("최근",values[-1]),("평균",mean),("최소",min(values)),("최대",max(values))], "unit": UNIT_LABELS.get(unit, unit),
                "dimensions": {"metric": kind, "location": location},
                "statistics": {"last": values[-1], "mean": mean, "minimum": min(values), "maximum": max(values)}})
            daily = {}
            for a, value in readings:
                daily[day_of(a)] = value
            if not for_tile and len(stats["charts"]) < 12:
                add_chart(name, UNIT_LABELS.get(unit, unit), daily, "line")
        stats["notes"].append("같은 장소, 같은 항목의 값끼리 비교해요.")
    elif module == "reproduction":
        eggs = [a for a in rows if a.payload["kind"] == "egg"]
        egg_count = sum((decimal(a.payload["eggs"]) for a in eggs), ZERO)
        if eggs:
            add("eggs_observed", "관찰한 알", egg_count if eggs else None, "개")
        if any(a.payload.get("kind")=="heat" for a in rows):
            add("heat_observations", "발정 관찰", sum(a.payload["kind"] == "heat" for a in rows) if rows else None, "건")
        daily = defaultdict(lambda: ZERO)
        for a in eggs:
            daily[day_of(a)] += decimal(a.payload["eggs"])
        changes = [a for a in rows if a.payload.get("kind") not in ("heat", "egg")]
        add("life_changes", "생활 변화", len(changes) if changes else None, "건")
        add_chart("생활 변화가 기록된 날", "건", Counter(day_of(a) for a in changes))
        if eggs:
            add_chart("이전 형식: 날짜별 관찰한 알", "개", daily)
        stats["notes"].append("생활에서 달라진 일을 모았어요.")
        stats["events"] = [{"date": day_of(a), "kind": label_choice(module, "kind", a.payload.get("kind")), "detail": a.payload.get("detail", ""), "id": a.pk} for a in reversed(rows)]
        groups("kind")
    elif module == "shedding":
        ongoing = [a for a in observed_records if a.status == "active" and not a.voided]
        add("active_records", "진행 중", len(ongoing) if observed_records else None, "건")
        durations = [Decimal(str((a.ended_at.astimezone(dt_timezone.utc) - a.occurred_at.astimezone(dt_timezone.utc)).total_seconds())) / Decimal(86400) for a in rows if a.ended_at]
        add("mean_completed_duration", "종료 기록 평균 기간", sum(durations, ZERO) / len(durations) if durations else None, "일", "시작과 종료 시각이 모두 있는 기록만 사용")
        groups("kind")
    elif module == "inventory":
        from care.inventory.ledger import (
            display_quantity,
            ledger,
            period_movement,
            event_rows,
        )
        # The stock read model includes explicitly linked food consumption as well as manual movements.
        cutoff = min(upper - timedelta(microseconds=1), now)
        if live_tile and member is not None and member.room_id == room.pk and lower <= now < upper:
            from care.inventory.supplies import current_stock_ledger
            result = current_stock_ledger(member)
        else:
            stock_rows = event_rows(room, until=cutoff)
            if member is not None:
                from care.inventory.supplies import filter_rows
                stock_rows = filter_rows(member, list(stock_rows))
            result = ledger(stock_rows, until=cutoff)
        low = 0
        for item in result["items"]:
            movement = period_movement(item, lower, upper)
            amount, unit = display_quantity(item["balance"], item["unit"])
            low += int(item["low"])
            stats["breakdown"].append({"label": item["name"] + (" · 구매 필요" if item["low"] else ""), "value": amount, "_raw_value": item["balance"], "_minimum_value":item["minimum"], "_complete":item["complete"], "unit": unit,
                "note": ("사용자 기준 " + compact(item["minimum"]) if item["minimum"] is not None else "구매 기준 없음") + (" · 사용량 빠진 기록 있음" if not item["complete"] else "") + (" · 자동 기록 포함 예상 잔량" if item.get('estimated') else "")})
            add("stock_used", item["name"] + " 기간 사용량", movement["used"], unit, "연결된 급여·사용량을 한 번씩 합산" + (" · 자동 기록 포함" if movement.get('automatic_records') else ""), item=item["name"])
            if item["unit"] == "g":
                add("stock_balance", item["name"] + " kg 잔량", item["balance"] / 1000, "kg", item=item["name"])
            if not for_tile and len(stats["charts"]) < 12:
                # Events are chronological. The last balance for a day carries
                # into subsequent dates, including the pre-period opening value.
                last_balance = {}
                current = ZERO
                for event in item["events"]:
                    if event["date"] < lower:
                        current = event["after"]
                    else:
                        last_balance[event["date"].astimezone(tz).date()] = event["after"]
                first_day = item["events"][0]["date"].astimezone(tz).date()
                daily = {}
                for day in dates(max(start, first_day), end):
                    current = last_balance.get(day, current)
                    daily[day] = current
                add_chart(item["name"] + " 잔량", unit, daily, "line")
        if result["items"]:
            stats["has_data"] = True
            primary(len(result["items"]), "품목")
            stats["primary_label"] = "잔량을 기록한 품목"
        add("low_stock_items", "구매 필요", low if result["items"] else None, "품목")
        stats["notes"].append("재고에 연결한 급여는 준 양만큼 빠져요. 수정하거나 취소하면 다시 계산해요.")
        stats["notes"].extend(issue["reason"] for issue in result["issues"])
    elif module == "expense":
        totals, categories, daily = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO), defaultdict(lambda: defaultdict(lambda: ZERO))
        for a in rows:
            p = a.payload
            amount = decimal(p["amount"])
            totals[p["currency"]] += amount
            categories[(p["category"], p["currency"])] += amount
            daily[p["currency"]][day_of(a)] += amount
        for currency, amount in totals.items():
            add("expense_total", currency + " 지출", amount, currency, currency=currency)
            add_chart("날짜별 지출", currency, daily[currency])
        if len(totals) == 1:
            currency, amount = next(iter(totals.items()))
            primary(amount, currency)
        elif len(totals) > 1:
            primary(len(totals), "개 통화")
        for (category, currency), amount in categories.items():
            stats["breakdown"].append({"label": str(label_choice(module, "category", category)), "value": compact(amount), "_raw_value": amount, "unit": currency, "dimensions": {"currency": currency, "category": category}})
        stats["notes"].append("통화별로 따로 합산해요.")
    if for_tile:
        # Dashboard cards format only their selected values in decorate_tile.
        return stats
    if not stats["charts"]:
        add_chart("날짜별 완료 기록", "건", count_daily)
    stats["notes"].append("완료한 기록만 모았어요.")
    from .display_values import decorate_stats
    return decorate_stats(stats)


def overview(member, end_date=None):
    room = member.room
    today = end_date or local_date(room)
    comparisons = [today, today - timedelta(days=7), today - relativedelta(months=1)]
    allowed = visible_modules(member)
    rows = list(Activity.objects.filter(room=room, module__in=allowed, voided=False, occurred_at__lt=bounds(room, today, today)[1]))
    settings = list(room.module_settings.all())
    used = {a.module for a in rows}
    cards = []
    for setting in settings:
        key = setting.key
        if key not in allowed or not (setting.enabled or key in used):
            continue
        samples = [get_statistics(room, key, endpoint - timedelta(days=6), endpoint, rows) for endpoint in comparisons]
        cards.append({"key": key, "spec": MODULES[key], "enabled": setting.enabled, "current": samples[0], "previous": samples[1], "month": samples[2]})
    return {"cards": cards, "dates": comparisons, "today": today,
            "period_note": "횟수·시간·양은 기준일을 포함한 최근 7일끼리 비교해요. 체중은 그날까지의 마지막 측정값, 재고는 그날 끝의 남은 양이에요. 1개월 전은 달력 기준이에요."}


def routine_schedule(member, day):
    room = member.room
    allowed = set(visible_modules(member))
    result = []
    enabled_now = set(room.module_settings.filter(enabled=True).values_list("key", flat=True))
    day_end = bounds(room, day, day)[1]
    past_config = room.module_versions.filter(effective_at__lt=day_end).first()
    enabled = enabled_now if day >= local_date(room) else set(past_config.settings.get("enabled", [])) if past_config else set()
    routines = list(room.routines.filter(start_date__lte=day).prefetch_related("versions"))
    runs = {str(r.item_id): r for r in RoutineRun.objects.filter(item__routine__room=room, date=day).select_related("activity")}
    participants = {str(m.pk): m.display_name for m in room.members.all()}
    for routine in routines:
        versions = [v for v in routine.versions.all() if v.effective_on <= day]
        if not versions:
            continue
        snap = versions[0].snapshot
        if not snap["active"] or day.weekday() not in snap["weekdays"] or (snap.get("end_date") and day.isoformat() > snap["end_date"]):
            continue
        items = []
        for item in snap["items"]:
            key = item["module"]
            if key not in allowed:
                continue
            run = runs.get(item["id"])
            activity = run.activity if run and run.activity and not run.activity.voided else None
            automatic = bool(activity and is_automatic(activity))
            done = bool(activity and activity.status == "done" and not automatic)
            skipped = bool(run and run.skipped_at and not activity)
            paused = key not in enabled and activity is None and not skipped
            items.append({"skipped": skipped, "id": item["id"], "key": key, "spec": MODULES[key], "activity": activity,
                          "paused": paused, "done": done, "automatic": automatic,
                          "status": "자동 기록 · 확인 전" if automatic else "완료" if done else "진행 중" if activity else "건너뜀" if skipped else "기능 사용 안 함" if paused else "완료 기록 없음"})
        if not items:
            continue
        pending_count = sum(not i["done"] and not i["paused"] and not i["skipped"] for i in items)
        scheduled_at = datetime.combine(day, time.fromisoformat(snap["at"]), ZoneInfo(room.timezone))
        result.append({"id": routine.pk, "name": snap["name"] if all(i["module"] in allowed for i in snap["items"]) else "공유된 루틴 활동",
                       "time": snap["at"][:5], "assignee": participants.get(snap.get("assignee_id"), "함께 담당"),
                       "items": items, "done": sum(i["done"] for i in items), "total": sum(not i["paused"] for i in items),
                       "overdue": scheduled_at < timezone.now() and pending_count > 0})
    return sorted(result, key=lambda row: (row["time"], row["name"]))
