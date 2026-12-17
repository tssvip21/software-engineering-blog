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
from care.modules import MODULES
from care.presentation.crosspet import record_preview, with_activity_flags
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


@never_cache
@require_GET
def overview(request):
    page = _spaces(request)
    now = timezone.now()
    members = list(with_activity_flags(page.object_list, now).prefetch_related("room__module_settings"))
    cards, pending, deadlines = [], [], []
    for member in members:
        room = member.room
        room._care_read_cache = {}
        if member.has_due_automatic_records:
            catch_up_room(room.pk)
            room.refresh_from_db()
            # A catch-up can add or change activities after the initial status probes.
            member.has_active = member.has_recent = member.has_planned = True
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
        alerts = schedule.notices(member, entries=entries, has_planned=member.has_planned)
        preview = record_preview(member, day, now)
        for activity in preview["planned"]:
            label = MODULES[activity.module].name
            title = str(activity.payload.get("routine_title") or activity.payload.get("detail") or label)[:100]
            local = activity.occurred_at.astimezone(zone)
            room_pending.append({"pet": room.name, "name": title, "module": label if title != label else "",
                                 "at": local.astimezone(datetime_timezone.utc), "state": "등록한 예정 기록",
                                 "local": local.strftime("%m.%d %H:%M %Z"),
                                 "url": reverse("record_detail", args=[room.pk, activity.pk])})
        pending.extend(sorted(room_pending, key=lambda row: (row["at"], row["name"]))[:4])
        cards.append({"member": member, "day": day, "remaining": len(remaining), "alerts": alerts[:4],
                      "alert_count": len(alerts), "ongoing_count": preview["ongoing_count"],
                      "ongoing": preview["ongoing"], "recent": preview["recent"]})
    request.crosspet_summary = True
    return render(request, "care/crosspet_today.html", {"title": "전체 오늘 일정", "page": page, "cards": cards,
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
    return render(request, "care/space/notice_preferences.html", {"title": "내 알림 설정", "form": form,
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
