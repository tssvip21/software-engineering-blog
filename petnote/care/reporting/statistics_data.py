"""Public statistics fields derived from authorized reports without HTML or ORM objects."""
from decimal import Decimal, InvalidOperation
from math import isfinite
from urllib.parse import urlencode

from django.urls import reverse

from care.modules import MODULES, SELECTABLE_MODULES
from .overview_charts import overview_focus, source_charts


def fields(data, names):
    return {key: data[key] for key in names if key in data}


def numeric(value):
    if value is None:
        return None
    try:
        decimal = Decimal(str(value))
        if decimal.is_finite():
            number = float(decimal)
            return number if isfinite(number) else None
    except (ValueError, InvalidOperation):
        pass
    return None


def measure(item):
    raw = item.get("_raw_value", item.get("value"))
    unit = item.get("_source_unit", item.get("unit", ""))
    value = numeric(raw)
    display = item.get("display")
    result = {"label": item["label"], "value": value, "unit": unit,
              "text": display.text if display else str(raw) if raw is not None else "", "note": item.get("note", "")}
    result.update(fields(item, ("key", "dimensions")))
    if "statistics" in item:
        result["statistics"] = {key: numeric(amount) for key, amount in item["statistics"].items()}
    if "_minimum_value" in item:
        result["minimum"] = numeric(item["_minimum_value"])
        result["complete"] = item["_complete"]
    if value is None and raw is not None:
        result["text_value"] = str(raw)
    if "_ratio" in item:
        result["percent"] = numeric(item["_ratio"])
    if "_parts" in item:
        result["parts"] = [{"label": label, "value": numeric(amount)} for label, amount in item["_parts"]]
    return result


def comparison(metric):
    show_total = metric.get("show_total", False) or metric["aggregation"] == "sum"

    def side(data):
        return {**fields(data, ("start", "end", "observed_days", "recorded_days", "records", "partial_days")),
                "value": numeric(data["value"]), "total": numeric(data["total"]) if show_total else None,
                "evidence_ids": data["ids"],
                "points": [{"date": p["date"], "value": numeric(p["value"]), "evidence_ids": p["ids"]}
                           for p in data["values"]]}
    change = metric["change"]
    return {**fields(metric, ("key", "name", "unit", "basis", "aggregation", "note", "quality", "low_sample")),
            "total_applicable": show_total, "previous": side(metric["before"]), "current": side(metric["recent"]),
            "change": {"available": change["available"], "value": numeric(change["delta"]),
                       "unit": change.get("unit_override") or metric["unit"], "percent": numeric(change["percent"]),
                       "direction": change["direction"]}}


def compact_card(card):
    result = fields(card, ("key", "title", "state", "has_data", "unit", "summary", "change", "breakdown",
                           "findings", "coverage", "series", "evidence_ids", "measurement_date", "time_minutes",
                           "weight_benchmarks", "activity_totals", "daily_context", "observation_grid", "signals", "event", "changes"))
    result["text"] = card["value"]
    # Clock-valued cards expose their numeric representation in time_minutes.
    result["value"] = card["raw_value"]
    result["chart"] = fields(card["chart"], ("kind", "label", "unit", "comparisons"))
    result["chart"]["events"] = [
        fields(event, ("date", "kind", "module", "ids")) for event in card["chart"]["events"]
    ]
    return result


def overview_data(report, period):
    integrated = report["integrated"]
    projection = overview_focus(report, include_intake=True)
    advice = [fields(item, ("action_key", "text", "kind", "priority", "card_keys", "evidence_ids"))
              for item in integrated["advice"]]
    return {"period": period, "coverage": integrated["coverage"],
               "cards": [compact_card(card) for card in integrated["cards"]], "advice": advice,
               "chart_data": source_charts(projection, report),
               "headlines": {"weight_note": projection["weight"]["note"],
                             "weight_observation": projection["weight"]["observation"],
                             "balance": fields(projection["balance"], ("value", "numeric_value", "unit", "caption"))},
               "evidence_ids": integrated["evidence_ids"]}


def module_data(module, canonical, enabled, stats, detail, period):
    comparisons = [comparison(metric) for metric in detail.get("measurements", ())]
    primary = {"label": stats["primary_label"], "value": numeric(stats.get("_primary_value")),
               "text": stats["primary_display"].text, "unit": stats.get("primary_unit", "")}
    return {"module": {"key": module, "canonical_key": canonical, "name": MODULES[module].name,
                           "enabled": enabled}, "period": period,
               "has_data": stats["has_data"], "count": stats["count"], "automatic_count": stats["automatic_count"],
               "primary": primary, "metrics": [measure(item) for item in stats["metrics"]],
               "breakdown": [measure(item) for item in stats["breakdown"]],
               "charts": [{"title": chart["title"], "unit": chart["unit"], "kind": chart["kind"],
                           "points": [{"date": p["date"], "value": numeric(p.get("_raw_value"))} for p in chart["points"]]}
                          for chart in stats["charts"]],
               "comparisons": comparisons, "evidence": stats["evidence"], "notes": stats["notes"],
               "measurement_date": stats.get("measurement_date"), "nutrition_basis": stats.get("nutrition_basis"),
               "reference": stats["reference"], "reference_note": stats["reference_note"],
               "weight_benchmarks": detail.get("weight_benchmarks")}


def display_text(value):
    if isinstance(value, dict):
        return value.get('text') or ''
    return getattr(value, 'text', '') if value is not None else ''


def integrated_module_details(report, room):
    enabled = set(report.get('enabled') or [])
    metrics = {item['key']: item for item in report.get('module_cards') or []}
    counts = {item['module']: item for item in report.get('counts') or []}
    result = []
    date_query = {'start': str(report.get('start') or ''), 'end': str(report.get('end') or '')}
    if report.get('mode'):
        date_query['mode'] = str(report['mode'])
    for key in SELECTABLE_MODULES:
        if key not in enabled or key not in MODULES:
            continue
        spec = MODULES[key]
        card, count = metrics.get(key), counts.get(key)
        entry = {'key': key, 'name': spec.name, 'icon': spec.icon, 'comparison': card, 'count': count,
                 'url': reverse('statistics', args=[room.pk, key]) + '?' + urlencode(date_query),
                 'records_url': (count or {}).get('url') or reverse('records', args=[room.pk]) + '?' + urlencode({**date_query, 'modules': key, 'state': 'done'}),
                 'headline': '기록 없음', 'headline_value': None, 'unit': '', 'caption': report.get('current_name') or '최근 기간'}
        if card:
            usable = [metric for metric in card.get('metrics') or [] if metric.get('recent', {}).get('value') is not None]
            if usable:
                recent = usable[0]['recent']
                entry.update(headline=display_text(recent.get('display')) or recent.get('text') or '—',
                             headline_value=numeric(recent.get('value')), unit=usable[0]['unit'],
                             caption=usable[0].get('name') or '최근 기록')
        if count and (count.get('recent') or not card):
            entry.update(headline=f"{count.get('recent', 0)}건", headline_value=count.get('recent', 0), unit='건', caption=count.get('name') or '남긴 기록')
        if key == 'weight' and report.get('latest_weight'):
            entry.update(headline=f"{report['latest_weight'].get('text', '—')} kg", headline_value=report['weight_benchmarks']['recent_measurements'][-1]['weight_kg'], unit='kg', caption='마지막 실제 측정')
        if key == 'inventory':
            entry.update(items=report.get('inventory', {}).get('items') or [],
                         headline=f"{len(report.get('inventory', {}).get('items') or [])}품목", headline_value=len(report['inventory']['items']), unit='품목', caption='기록된 물품')
        if key == 'expense':
            entry['expenses'] = report.get('expenses') or []
            if entry['expenses']:
                entry['headline'] = display_text(entry['expenses'][0].get('recent_display')) or '—'
                entry['caption'] = '통화별 지출'
                entry['headline_value'] = numeric(entry['expenses'][0]['recent']) if entry['expenses'][0]['recent_records'] else None
                entry['unit'] = entry['expenses'][0]['currency']
        if key == 'training':
            entry['training_rates'] = report.get('training_rates') or []
        if key == 'observation':
            entry['notes'] = report.get('notes') or []
        result.append(entry)
    return result

def module_index_data(report, room, period):
    modules = []
    for entry in integrated_module_details(report, room):
        item = fields(entry, ("key", "name", "headline", "headline_value", "unit", "caption"))
        item["comparison_keys"] = [metric["key"] for metric in (entry["comparison"] or {}).get("metrics", [])]
        count = entry["count"]
        item["counts"] = (fields(count, ("name", "before", "recent", "delta", "days", "has_data", "breakdown"))
                          if count is not None else None)
        modules.append(item)
    relations = []
    for item in report["relations"]:
        relation = fields(item, ("key", "title", "available", "message", "action", "source", "source_url"))
        relation["facts"] = [
            {**fields(fact, ("key", "module", "name", "unit", "coverage", "previous_observed_days", "current_observed_days")),
             "previous_value": numeric(fact["before_value"]), "current_value": numeric(fact["recent_value"])}
            for fact in item["facts"]
        ]
        relations.append(relation)
    return {"period": period, "modules": modules, "relations": relations}
