"""A read-only view across spaces, with actions kept inside the selected pet's room."""
from datetime import timezone as datetime_timezone
from zoneinfo import ZoneInfo

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import OperationalError
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods

from care import services
from care.inventory.supplies import filter_rows, visible_records
from care.models import Activity
from care.modules import MODULES
from care.reporting.stats import bounds
from care.services import schedule
from care.services.access import my_memberships
from care.services.automation import catch_up_room
from care.services.notice_preferences import NOTICE_TYPES, preference_state, save_notice_choices, selection


def _spaces(request):
    if not request.user.is_authenticated:
        raise PermissionDenied("계정으로 로그인한 뒤 내 공간을 모아 볼 수 있어요.")
    memberships = my_memberships(request).order_by("room__name", "room_id")
    return Paginator(memberships, 4).get_page(request.GET.get("page"))


def _state(page, members):
    return [page.number, page.paginator.count, [[str(m.room_id), m.room.revision,
            m.navigation_context, m.last_dismissal or 0, bool(m.has_due_automatic_records)] for m in members]]


@never_cache
@require_GET
def overview_state(request):
    page = _spaces(request)
    return JsonResponse({"state": _state(page, page.object_list), "time": int(timezone.now().timestamp())})


def _record_links(query, member, zone):
    fields = ("pk", "module", "occurred_at", "payload___provenance__source", "payload__result")
    links = []
    for pk, module, at, source, result in query.values_list(*fields)[:3]:
        label = MODULES[module].name
        if source == "automatic":
            label += " · 자동 기록(확인 전)"
        elif source == "confirmed":
            label += " · 수행 확인"
        if module == "medication" and result == "skipped":
            label += " · 미투약"
        links.append({"title": label, "local": at.astimezone(zone).strftime("%m.%d %H:%M %Z"),
                      "url": reverse("record_detail", args=[member.room_id, pk])})
    return links


@never_cache
@require_GET
def overview(request):
    page = _spaces(request)
    members = list(page.object_list.prefetch_related("room__module_settings"))
    now = timezone.now()
    cards, pending, deadlines = [], [], []
    for member in members:
        room = member.room
        room._care_read_cache = {}
        if member.has_due_automatic_records:
            catch_up_room(room.pk)
            room.refresh_from_db()
        zone = ZoneInfo(room.timezone)
        day = now.astimezone(zone).date()
        entries = schedule.opportunities(member, day, day, now=now, include_links=False)
        remaining = [e for e in entries if not (e["paused"] or e["done"] or e["skipped"])]
        deadlines.append(schedule.next_schedule_change(room, day, entries))
        # Limit each room's contribution before merging the preview in absolute time.
        room_pending = []
        for row in remaining[:4]:
            room_pending.append({"pet": room.name, "name": row["name"], "module": row["spec"].name,
                            "at": row["at"].astimezone(datetime_timezone.utc), "state": row["state"],
                            "local": row["at"].strftime("%m.%d %H:%M %Z"),
                            "url": reverse("routines", args=[room.pk]) + "#item-" + row["item_id"]})
        alerts = schedule.notices(member, entries=entries)
        records = visible_records(member, Activity.objects.filter(voided=False))
        lower, upper = bounds(room, day, day)
        planned = records.filter(status="planned", occurred_at__gte=lower, occurred_at__lt=upper)
        planned = planned.only("pk", "room_id", "module", "payload", "note", "created_at", "occurred_at")
        for activity in filter_rows(member, planned.order_by("occurred_at", "pk")[:4]):
            label = MODULES[activity.module].name
            title = str(activity.payload.get("routine_title") or activity.payload.get("detail") or label)[:100]
            local = activity.occurred_at.astimezone(zone)
            room_pending.append({"pet": room.name, "name": title, "module": label if title != label else "",
                                 "at": local.astimezone(datetime_timezone.utc), "state": "등록한 예정 기록",
                                 "local": local.strftime("%m.%d %H:%M %Z"),
                                 "url": reverse("record_detail", args=[room.pk, activity.pk])})
        pending.extend(sorted(room_pending, key=lambda row: (row["at"], row["name"]))[:4])
        records = records.filter(occurred_at__lte=now)
        ongoing = records.filter(status="active").order_by("-occurred_at", "pk")
        cards.append({"member": member, "day": day, "remaining": len(remaining), "alerts": alerts[:4],
                      "alert_count": len(alerts), "ongoing_count": ongoing.count(),
                      "ongoing": _record_links(ongoing, member, zone),
                      "recent": _record_links(records.filter(status="done").order_by("-occurred_at", "pk"), member, zone)})
    request.crosspet_summary = True
    return render(request, "care/crosspet_today.html", {"title": "모든 공간의 오늘", "page": page, "cards": cards,
                  "pending": sorted(pending, key=lambda row: (row["at"], row["pet"], row["name"])),
                  "state": _state(page, members), "deadline": int(min(deadlines).timestamp()) if deadlines else 0})


class NoticeChoices(forms.Form):
    enabled = forms.BooleanField(required=False, label="이 공간의 내 알림 표시")
    types = forms.MultipleChoiceField(choices=NOTICE_TYPES.items(), widget=forms.CheckboxSelectMultiple,
                                      required=False, label="표시할 종류")
    previous = forms.RegexField(regex=r"^[01]{5}$", widget=forms.HiddenInput)


@never_cache
@require_http_methods(["GET", "POST"])
def preferences(request, room_id):
    room, member = services.get_room(request, room_id)
    form = NoticeChoices(request.POST if request.method == "POST" else None,
                         initial={"enabled": member.notices_enabled, "types": selection(member),
                                  "previous": preference_state(member)})
    status = 200
    if request.method == "POST":
        if form.is_valid():
            try:
                save_notice_choices(member, form.cleaned_data["enabled"], form.cleaned_data["types"],
                                    form.cleaned_data["previous"])
                messages.success(request, "이 공간의 내 알림 설정을 저장했어요.")
                return redirect("notice_preferences", room.pk)
            except ValidationError as exc:
                form.add_error(None, exc)
                status = 409 if isinstance(exc, services.Conflict) else 422
            except OperationalError:
                form.add_error(None, "지금은 저장할 수 없어요. 잠시 후 다시 시도해 주세요.")
                status = 503
        else:
            status = 422
    return render(request, "care/notice_preferences.html", {"title": "내 알림 설정", "form": form,
                  "stale": status == 409, "active_tab": "preferences"}, status=status)


@never_cache
@require_GET
def open_notice(request, room_id, kind, pk):
    room, member = services.get_room(request, room_id, navigation=False)
    if kind in NOTICE_TYPES:
        current = schedule.notices(member, only_type=kind)
        for row in current:
            if (str(row["resource_id"]) == str(pk) and row["key"] == request.GET.get("key")
                    and row["stage"] == request.GET.get("stage")):
                return redirect(row["target_url"])
    messages.info(request, "이 알림이 바뀌었거나 종료됐어요. 현재 일정을 확인해 주세요.")
    return redirect("today", room.pk)
