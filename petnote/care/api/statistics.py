"""Versioned read contract for the same permission-scoped statistics as the web pages."""
from datetime import date, datetime, time, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from django.http import Http404
from django.urls import path, reverse
from django.utils import timezone

from care import services
from care.forms import StatsFilterForm
from care.reporting import module_reports
from care.reporting.statistics_data import comparison, fields, module_data, module_index_data, overview_data
from care.reporting.stats import get_statistics
from care.services.schedule import logical_module

from .common import ApiProblem, ok, room_endpoint


def period_for(request, room):
    query = request.GET
    now = timezone.now()
    today = now.astimezone(ZoneInfo(room.timezone)).date()
    end = query.get("end", (today - timedelta(days=1)).isoformat())
    if "start" in query:
        if "days" in query or "end" not in query:
            raise ApiProblem(422, "validation_error", "시작일과 종료일을 함께 입력해 주세요.")
        start = query["start"]
    else:
        days = query.get("days", "7")
        if days not in ("7", "30", "90"):
            raise ApiProblem(422, "validation_error", "기간은 7, 30, 90일 중에서 선택해 주세요.")
        try:
            start = (date.fromisoformat(end) - timedelta(days=int(days) - 1)).isoformat()
        except (ValueError, OverflowError):
            raise ApiProblem(422, "validation_error", "종료일은 연-월-일 형식으로 입력해 주세요.") from None
    for name, raw in (("start", start), ("end", end)):
        try:
            if date.fromisoformat(raw).isoformat() != raw:
                raise ValueError()
        except ValueError:
            raise ApiProblem(422, "validation_error", "날짜는 YYYY-MM-DD 형식으로 입력해 주세요.",
                             {name: [{"code": "invalid", "message": "날짜 형식을 확인해 주세요."}]}) from None
    form = StatsFilterForm({"start": start, "end": end})
    if not form.is_valid():
        raise ApiProblem(422, "validation_error", "통계 기간을 확인해 주세요.", form.errors.get_json_data())
    start, end = form.cleaned_data["start"], form.cleaned_data["end"]
    return start, end, now


def period_info(start, end, room, now):
    length = (end - start).days + 1
    local_now = now.astimezone(ZoneInfo(room.timezone))
    includes_today = end == local_now.date()
    as_of = local_now if includes_today else datetime.combine(end + timedelta(days=1), time.min, local_now.tzinfo)
    note = ("오늘은 아직 하루가 끝나지 않았어요. 지금까지 기록한 값이어서 "
            "이전 기간과의 차이는 오늘 기록을 더하면 달라질 수 있어요." if includes_today else None)
    return {"start": start, "end": end, "days": length, "previous_start": start - timedelta(days=length),
            "previous_end": start - timedelta(days=1), "timezone": room.timezone, "as_of": as_of.isoformat(),
            "includes_today": includes_today, "partial_day_note": note}


def period_url(route, start, end, *args):
    return reverse("api_v1:" + route, args=args) + "?" + urlencode({"start": start.isoformat(), "end": end.isoformat()})


@room_endpoint("GET")
def statistics(request, member):
    start, end, now = period_for(request, member.room)
    report = module_reports.build_report(member, end=end, period_start=start, now=now, integrated_only=True)
    data = overview_data(report, period_info(start, end, member.room, now))
    data["modules_url"] = period_url("statistics-modules", start, end, member.room_id)
    for card in data["cards"]:
        card["evidence_url"] = period_url("statistics-card-evidence", start, end, member.room_id, card["key"])
    return ok(data)


@room_endpoint("GET")
def card_evidence(request, member, card):
    if card not in {"weight", "balance", "pattern", "condition", "care"}:
        raise Http404()
    start, end, now = period_for(request, member.room)
    report = module_reports.build_report(member, end=end, period_start=start, now=now, integrated_only=True)
    detail = next(item for item in report["integrated"]["cards"] if item["key"] == card)
    return ok({"key": card, "period": period_info(start, end, member.room, now), "count": len(detail["evidence"]),
               "records": [fields(item, ("id", "date", "occurred_at", "module", "source")) for item in detail["evidence"]]})


@room_endpoint("GET")
def module_index(request, member):
    start, end, now = period_for(request, member.room)
    report = module_reports.build_report(member, end=end, period_start=start, now=now, module_index_only=True)
    data = module_index_data(report, member.room, period_info(start, end, member.room, now))
    for item in data["modules"]:
        item["statistics_url"] = period_url("statistics-module", start, end, member.room_id, item["key"])
    return ok(data)


def comparison_detail(member, module, start, end, now):
    canonical = logical_module(module)
    enabled = any(s.key == canonical and s.enabled for s in services.read_module_settings(member.room))
    report = (module_reports.build_report(member, end=end, period_start=start, now=now, module=module, card_only=True)
              if enabled and canonical in module_reports.COMPARISON_MODULES else {})
    return canonical, enabled, report


@room_endpoint("GET")
def module_statistics(request, member, module):
    services.require_module(member, module)
    room = member.room
    start, end, now = period_for(request, room)
    canonical, enabled, detail = comparison_detail(member, module, start, end, now)
    stats = get_statistics(room, module, start, end, member=member, include_evidence=True, now=now)
    data = module_data(module, canonical, enabled, stats, detail, period_info(start, end, room, now))
    for item in data["comparisons"]:
        item["evidence_url"] = period_url("statistics-metric-evidence", start, end, room.pk, module, item["key"])
    return ok(data)


@room_endpoint("GET")
def metric_evidence(request, member, module, metric):
    services.require_module(member, module)
    start, end, now = period_for(request, member.room)
    requested = request.GET.get("side", "all")
    if requested not in {"all", "previous", "current"}:
        raise ApiProblem(422, "validation_error", "비교 구간은 all, previous, current 중에서 선택해 주세요.")
    _, _, report = comparison_detail(member, module, start, end, now)
    selected = next((item for item in report.get("measurements", ()) if item["key"] == metric), None)
    if selected is None:
        raise Http404()
    result = comparison(selected)
    sides = ("previous", "current") if requested == "all" else (requested,)
    return ok({"module": module, "key": metric, "unit": result["unit"], "basis": result["basis"],
               "total_applicable": result["total_applicable"],
               "period": period_info(start, end, member.room, now), "side": requested,
               "periods": {side: result[side] for side in sides}})


urlpatterns = [
    path("rooms/<uuid:room_id>/statistics/", statistics, name="statistics"),
    path("rooms/<uuid:room_id>/statistics/cards/<slug:card>/evidence/", card_evidence, name="statistics-card-evidence"),
    path("rooms/<uuid:room_id>/statistics/modules/", module_index, name="statistics-modules"),
    path("rooms/<uuid:room_id>/statistics/modules/<slug:module>/metrics/<slug:metric>/evidence/",
         metric_evidence, name="statistics-metric-evidence"),
    path("rooms/<uuid:room_id>/statistics/modules/<slug:module>/", module_statistics, name="statistics-module"),
]
