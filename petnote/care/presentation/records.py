"""Authorized record-card data shared by page and fragment rendering."""

from care import services
from care.modules import MODULES, record_input_payload, record_summary


def record_card(activity, member, *, hidden_names=None):
    from care.inventory.supplies import hidden_stock_names, require_record_access
    if activity.module == "inventory" and hidden_names is None:
        hidden_names = hidden_stock_names(member)
    require_record_access(member, activity, hidden_names=hidden_names)
    activity.spec = MODULES[activity.module]
    activity.can_edit = services.can_edit_record(member, activity, hidden_names=hidden_names) and not activity.voided
    payload = record_input_payload(activity.module, activity.payload)
    activity.brief = record_summary(activity.module, payload)
    if activity.module == "medication" and activity.status == "planned" and payload.get("result") == "given":
        activity.brief = activity.brief.removesuffix("투약함") + "투약 예정"
    activity.display_status = "취소됨" if activity.voided else activity.get_status_display()
    origin = payload.get('_provenance') or {}
    activity.origin_label = {'automatic': '자동 기록 · 설정값', 'confirmed': '자동 기록 · 수행 확인'}.get(origin.get('source'), '')
    activity.scheduled_time = origin.get('time_basis') == 'scheduled'
    if activity.origin_label and not activity.voided:
        activity.display_status = activity.origin_label
    return activity


def record_cards(activities, member):
    activities = list(activities)
    from care.inventory.supplies import hidden_stock_names
    hidden = hidden_stock_names(member) if any(row.module == "inventory" for row in activities) else set()
    return [record_card(row, member, hidden_names=hidden) for row in activities]


def routine_reference(activity, member):
    """Read the name permitted for this linked item's date, including older versions."""
    from care.models import RoutineRun
    from care.services.completion import safe_title
    link = RoutineRun.objects.filter(activity=activity, item__routine__room_id=member.room_id).select_related('item__routine').first()
    if link is None or link.item.module != activity.module:
        return None
    version = services.effective_routine(link.item.routine, link.date)
    title = safe_title(member, version) if version else '공유된 루틴 활동'
    return {'date': link.date, 'name': title, 'item_id': str(link.item_id)}
