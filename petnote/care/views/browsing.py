"""Category-first record browsing and narrowly scoped module configuration."""
import uuid
from datetime import date

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import OperationalError, transaction
from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils.functional import SimpleLazyObject
from django.views.decorators.http import require_GET, require_http_methods

from care import services
from care.json_inputs import load_json
from care.models import Activity
from care.modules import MODULES
from care.presentation.overview import GROUPS
from care.presentation.records import record_return as record_return, with_return
from care.reporting.stats import bounds
from care.services.configuration import apply_category, category_state
from care.services.organization import CATEGORY_OF, CATEGORY_SCOPES
from care.services.record_browsing import category_counts, category_previews, search_records
from care.services.record_visibility import prepare_routine_versions


@transaction.atomic
@require_http_methods(["GET", "POST"])
def category_config(request, room_id, category):
    room, member = services.get_room(request, room_id)
    services.require_manager(member)
    if category not in CATEGORY_SCOPES:
        raise Http404()
    if request.method == "GET":
        return JsonResponse(category_state(room, category))
    try:
        result = apply_category(member, category, load_json(request.body))
        result["message"] = "선택한 항목을 적용했어요."
        return JsonResponse(result)
    except services.Conflict as exc:
        return JsonResponse({"ok": False, "message": " ".join(exc.messages)}, status=409)
    except (ValueError, TypeError, ValidationError) as exc:
        return JsonResponse({"ok": False, "message": " ".join(exc.messages) if isinstance(exc, ValidationError) else "선택을 읽지 못했어요. 다시 시도해 주세요."}, status=400)
    except OperationalError:
        return JsonResponse({"ok": False, "message": "지금은 저장할 수 없어요. 잠시 후 다시 적용해 주세요."}, status=503)


@require_GET
def records(request, room_id):
    from care.presentation.records import record_card
    room, member = services.get_room(request, room_id)
    from care.context import layout_template
    from care.presentation.timeline import render_day
    mobile = layout_template(request) == "care/layout_mobile.html"
    # On phones the record tab opens on one day; the full list stays one tap away.
    if request.GET.get("view") == "day" or (mobile and not set(request.GET) - {"layout"}):
        return render_day(request, room, member)
    allowed = set(services.visible_modules(member))
    from care.inventory.supplies import hidden_stock_names, visible_records
    hidden = hidden_stock_names(member)
    qs = visible_records(member, Activity.objects.filter(room=room, module__in=allowed).select_related("author", "performer"), hidden_names=hidden)
    category = request.GET.get("category", "")
    if category and category not in CATEGORY_SCOPES:
        raise Http404()
    module = request.GET.get("module", "")
    selected_modules = request.GET.get("modules", "")
    selected_group = request.GET.get("group", "")
    if module and module not in allowed:
        raise PermissionDenied()
    selected_keys = []
    legacy_keys = []
    if selected_modules:
        keys = selected_modules.split(",")
        if len(keys) > len(MODULES) or any(k not in allowed for k in keys):
            raise PermissionDenied()
        selected_keys = keys
    if selected_group:
        if selected_group not in GROUPS:
            raise Http404()
        legacy_keys = set(GROUPS[selected_group][1]) & allowed
    if module:
        category = category or CATEGORY_OF[module]
    state = request.GET.get("state", "valid")
    if state == "cancelled":
        qs = qs.filter(voided=True)
    elif state in ("done", "active", "planned"):
        qs = qs.filter(voided=False, status=state)
    elif state != "all":
        state = "valid"
        qs = qs.filter(voided=False)
    problem = ""
    author = request.GET.get("author", "")
    if author:
        try:
            qs = qs.filter(author_id=uuid.UUID(author))
        except ValueError:
            problem = "기록한 사람을 다시 선택해 주세요."
            qs = qs.none()
    begin, end = request.GET.get("start", ""), request.GET.get("end", "")
    try:
        if begin:
            start_day = date.fromisoformat(begin)
            qs = qs.filter(occurred_at__gte=bounds(room, start_day, start_day)[0])
        if end:
            end_day = date.fromisoformat(end)
            qs = qs.filter(occurred_at__lt=bounds(room, end_day, end_day)[1])
        if begin and end and start_day > end_day:
            raise ValueError()
    except (ValueError, OverflowError):
        problem = "조회할 시작일과 종료일을 확인해 주세요."
        qs = qs.none()
    query = request.GET.get("q", "").strip()[:100]
    qs = search_records(member, qs, query, allowed)
    categories = category_counts(qs, allowed, category=category)
    # Navigation counts reflect the same date/search/person filters before a
    # single activity is chosen. Category links clear that activity selection.
    if selected_keys:
        qs = qs.filter(module__in=selected_keys)
    if selected_group:
        qs = qs.filter(module__in=legacy_keys)
    if module:
        qs = qs.filter(module=module)
    root = reverse("records", args=[room.pk])
    return_to = request.get_full_path()
    def link(**changes):
        params = request.GET.copy()
        params.pop("page", None)
        for k, v in changes.items():
            params.pop(k, None)
            if v:
                params[k] = v
        return root + ("?" + params.urlencode() if params else "")
    def prepare_cards(rows):
        rows = list(rows)
        versions = prepare_routine_versions(member, ((row.module, row.payload) for row in rows))
        for activity in rows:
            record_card(activity, member, hidden_names=hidden, versions=versions)
            activity.detail_url = with_return(reverse("record_detail", args=[room.pk, activity.pk]), return_to)
        return rows
    for entry in categories:
        key = entry['key']
        entry.update(selected=category == key, url=link(category=key, module="", modules="", group=""))
        for item in entry['modules']:
            item['url'] = link(category=key, module=item['key'], modules="", group="")
    matching = qs.filter(module__in=CATEGORY_SCOPES[category][1]) if category else qs
    def record_page():
        page = Paginator(matching, 20).get_page(request.GET.get("page"))
        page.object_list = prepare_cards(page.object_list)
        return page

    # The all-categories view renders previews only. Keep its full page available
    # for consumers of the response context without querying and formatting it.
    page = SimpleLazyObject(record_page)
    from care.presentation.records import day_groups
    record_days = SimpleLazyObject(lambda: day_groups(page.object_list, matching, room)) if category else []
    sections = []
    if not category:
        previews = category_previews(qs, categories)
        for entry in categories:
            recent = prepare_cards(previews.get(entry["key"], ()))
            sections.append({**entry, "recent": recent})
    params = request.GET.copy()
    params.pop("page", None)
    if category:
        params["category"] = category
    scope = [k for k in CATEGORY_SCOPES[category][1] if k in allowed] if category else [k for k in MODULES if k in allowed]
    return render(request, "care/records/records.html", {"title": "전체 기록", "active_tab": "records", "live_page": True,
        "page_obj": page, "record_days": record_days, "record_categories": categories, "record_sections": sections, "selected_category": category,
        "category_label": CATEGORY_SCOPES[category][0] if category else "분류별 기록", "selected_module": module,
        "selected_modules": selected_modules, "selected_group": selected_group, "selected_state": state,
        "selected_author": author, "module_choices": [(k, MODULES[k].name) for k in scope],
        "authors": room.members.order_by("display_name"), "start": begin, "end": end, "query": query,
        "problem": problem, "query_params": params.urlencode(), "all_categories_url": link(category="", module="", modules="", group=""),
        "filters_active": bool(begin or end or query or author or state != "valid"),
        "filtered_scope": bool(selected_modules or selected_group), "return_to": return_to})
