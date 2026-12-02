"""Explicit schedule opportunities and personal notices, not inferred care compliance."""
from collections import defaultdict
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import OuterRef, Subquery
from django.urls import reverse
from django.utils import timezone

from care import services
from care.models import Activity, NoticeDismissal, RoutineRun, RoutineVersion
from care.modules import MODULES, RETIRED_MODULES
from care.services import cadences
from care.services.common import scheduled_instant


def logical_module(key):
    return RETIRED_MODULES.get(key, key)


def opportunities(member, start, end, *, now=None, include_links=True):
    """Replay versioned configurations: a later edit cannot invent older obligations."""
    now = now or timezone.now()
    room = member.room
    allowed = set(services.visible_modules(member))
    tz = ZoneInfo(room.timezone)
    today = now.astimezone(tz).date()
    if end < start or (end-start).days > 366:
        raise ValueError("Schedule range must be between 0 and 366 days")
    # One initial snapshot per routine suffices, including years of older edits.
    initial = RoutineVersion.objects.filter(routine_id=OuterRef('pk'), effective_on__lte=start)
    routines = list(room.routines.filter(start_date__lte=end).annotate(
        initial_snapshot=Subquery(initial.values('snapshot')[:1])).values_list('pk', 'start_date', 'initial_snapshot'))
    snapshots = {key: snapshot for key, _, snapshot in routines}
    changes = defaultdict(list)
    if start < end and routines:
        newer = RoutineVersion.objects.filter(routine__room=room, effective_on__gt=start, effective_on__lte=end)
        for key, day, snapshot in newer.order_by('effective_on', 'pk').values_list('routine_id', 'effective_on', 'snapshot'):
            changes[day].append((key, snapshot))
    historical = {}
    if start < today:
        lo = datetime.combine(start + timedelta(days=1), time.min, tz)
        hi = datetime.combine(min(today, end + timedelta(days=1)), time.min, tz)
        anchor = room.module_versions.filter(effective_at__lt=lo).order_by('-effective_at', '-pk').values_list('settings', flat=True).first()
        historical[start] = set((anchor or {}).get('enabled', []))
        if lo < hi:
            newer = room.module_versions.filter(effective_at__gte=lo, effective_at__lt=hi).order_by('effective_at', 'pk')
            for instant, settings in newer.values_list('effective_at', 'settings'):
                historical[instant.astimezone(tz).date()] = set(settings.get('enabled', []))
    current_enabled = {setting.key for setting in services.read_module_settings(room) if setting.enabled}
    runs = { (str(r.item_id), r.date):r for r in RoutineRun.objects.filter(item__routine__room=room,date__gte=start,date__lte=end).select_related('activity__automatic_occurrence') }
    from care.inventory.supplies import hidden_stock_names, record_visible
    private_names = hidden_stock_names(member) if any(run.activity_id and run.activity.module == "inventory" for run in runs.values()) else set()
    entries = []
    routine_ids = {key: str(key) for key, _, _ in routines}
    restricted = len(allowed) != len(MODULES)
    enabled = current_enabled
    for offset in range((end-start).days+1):
        day = start+timedelta(days=offset)
        day_text = day.isoformat()
        weekday = day.weekday()
        instants = {}
        if day >= today:
            enabled = current_enabled
        elif day in historical:
            enabled = historical[day]
        snapshots.update(changes.get(day, ()))
        for routine_id, routine_start, _ in routines:
            if day < routine_start:
                continue
            snap = snapshots[routine_id]
            if not snap or not snap.get('active') or weekday not in snap.get('weekdays',[]):
                continue
            if snap.get('start_date') and day_text < snap['start_date']:
                continue
            if snap.get('end_date') and day_text > snap['end_date']:
                continue
            wall_time = snap['at']
            if wall_time not in instants:
                instants[wall_time] = scheduled_instant(day, time.fromisoformat(wall_time), tz)
            at = instants[wall_time]
            if at is None:
                continue
            mixed_private = restricted and any(i['module'] not in allowed for i in snap['items'])
            for item in snap['items']:
                key = item['module']
                if key not in allowed:
                    continue
                run = runs.get((item['id'],day))
                activity = run.activity if run and run.activity_id and not run.activity.voided else None
                if activity and (activity.module != key or activity.occurred_at > now or not record_visible(member, activity, hidden_names=private_names)):
                    activity = None
                automatic = bool(activity and activity.payload.get('_provenance', {}).get('source') == 'automatic')
                done = bool(activity and not automatic and activity.status == 'done' and (not activity.ended_at or activity.ended_at <= now))
                skipped = bool(run and run.skipped_at and not activity)
                paused = key not in enabled and not activity and not skipped
                due = at <= now and not paused
                occurrence = getattr(activity, 'automatic_occurrence', None) if automatic else None
                can_confirm = bool(occurrence and services.can_edit_record(member, activity))
                confirm_url = reverse('automation_confirm', args=[room.pk, occurrence.pk]) if include_links and can_confirm else None
                entries.append({'key':item['id']+':'+day_text, 'item_id':item['id'],'routine_id':routine_ids[routine_id],
                    'date':day,'at':at,'name':'공유된 루틴 활동' if mixed_private else snap['name'],
                    'note':'' if mixed_private else snap.get('note',''), 'module':key,'logical_module':logical_module(key),
                    'spec':MODULES[key], 'preset_id':item.get('preset_id'), 'active':bool(activity and activity.status=='active'),
                    'activity':activity,'done':done,'automatic':automatic,'skipped':skipped,'paused':paused,'due':due,
                    'state':'자동 기록 · 수행 미확인' if automatic else '완료' if done else '건너뜀' if skipped else '진행 중' if activity else '기능 사용 안 함' if paused else '완료 기록 없음' if due else '예정',
                    'confirm_url':confirm_url, 'can_confirm':can_confirm,
                    'record_url':reverse('record_detail',args=[room.pk,activity.pk]) if include_links and activity else None})
    preset_ids = {entry['preset_id'] for entry in entries if entry['preset_id']}
    if include_links and preset_ids:
        from care.services.presets import visible_presets
        visible_ids = {str(pk) for pk in visible_presets(member).filter(pk__in=preset_ids, active=True).values_list('pk', flat=True)}
        for entry in entries:
            if entry['preset_id'] not in visible_ids:
                entry['preset_id'] = None
    return sorted(entries,key=lambda row:(row['at'],row['name'],row['item_id']))


def completion_summary(member,start,end,*,now=None):
    rows = opportunities(member,start,end,now=now)
    eligible = [x for x in rows if x['due'] or x['done'] or x['automatic'] or x['skipped']]
    by_module = {}
    for row in eligible:
        key = row['logical_module']
        summary = by_module.setdefault(key,{'module':key,'name':MODULES[key].name,'planned':0,'done':0,'automatic':0,'skipped':0,'unrecorded':0,'rows':[]})
        summary['planned'] += 1
        summary['done'] += int(row['done'])
        summary['automatic'] += int(row['automatic'])
        summary['skipped'] += int(row['skipped'])
        summary['unrecorded'] += int(not row['done'] and not row['automatic'] and not row['skipped'])
        summary['rows'].append(row)
    for item in by_module.values():
        item['percent'] = round(item['done'] / item['planned'] * 100,1) if item['planned'] else None
    return {'rows':rows,'modules':list(by_module.values()),'planned':len(eligible),
            'done':sum(x['done'] for x in eligible),'automatic':sum(x['automatic'] for x in eligible),'skipped':sum(x['skipped'] for x in eligible),
            'unrecorded':sum(not x['done'] and not x['automatic'] and not x['skipped'] for x in eligible),
            'basis':'사용자가 설정한 일정 중 시점이 도래했거나 결과를 남긴 항목. 자동 생성은 수행 미확인으로 구분하며, 미기록은 미실시로 단정하지 않아요.'}


def relative_date(day,today):
    delta = (day-today).days
    return f'{delta}일 남음' if delta>0 else '오늘 예정' if delta==0 else f'{-delta}일 지남'


def notice_stage(delta):
    if delta>7: return None
    if delta>3: return 'week'
    if delta>1: return 'soon'
    if delta==1: return 'tomorrow'
    if delta==0:return 'due'
    return 'overdue'


def notices(member,*,include_dismissed=False):
    """In-app heads-up only. Closing does not complete, snooze, or delete a schedule."""
    if not include_dismissed and not member.notices_enabled:
        return []
    today=services.local_date(member.room)
    rows=[]
    for state in cadences.schedule(member):
        due=state['next_due'];delta=(due-today).days
        stage=notice_stage(delta)
        if stage is None:continue
        c=state['cadence'];key=f'cadence:{c.pk}:{c.version}:{due.isoformat()}'
        rows.append({'key':key,'stage':stage,'title':c.title,'due':due,'timing':relative_date(due,today),
                     'module':c.module,'resource_id':c.pk,'resource_type':'cadence','url':reverse('cadence_list',args=[member.room_id]),'kind':'완료 후 간격 알림'})
    allowed=services.visible_modules(member)
    from care.inventory.supplies import filter_rows
    zone = ZoneInfo(member.room.timezone)
    upper = datetime.combine(today + timedelta(days=8), time.min, zone)
    planned = Activity.objects.filter(room=member.room, module__in=allowed, status="planned",
                                      voided=False, occurred_at__lt=upper).only("id", "room_id", "module", "payload", "occurred_at", "version")
    for record in filter_rows(member, planned):
        due=record.occurred_at.astimezone(zone).date();stage=notice_stage((due-today).days)
        if stage is None:continue
        key=f'planned:{record.pk}:{record.version}:{due.isoformat()}'
        rows.append({'key':key,'stage':stage,'title':str(record.payload.get('routine_title') or record.payload.get('detail') or MODULES[record.module].name)[:100],
                     'due':due,'timing':relative_date(due,today),'module':record.module,
                     'resource_type':'record','resource_id':record.pk,
                     'url':reverse('record_detail',args=[member.room_id,record.pk]),'kind':'등록한 예정 기록'})
    rows.sort(key=lambda r:(r['due'],r['title']))
    if include_dismissed:return rows
    if not rows:
        return []
    # Only dismissals for notices that are currently eligible can affect this response.
    keys = [row['key'] for row in rows]
    hidden = set()
    for i in range(0, len(keys), 500):
        hidden.update(member.notice_dismissals.filter(notice_key__in=keys[i:i+500]).values_list("notice_key", "stage"))
    return [row for row in rows if (row['key'],row['stage']) not in hidden]


@transaction.atomic
def dismiss(member,key,stage):
    member=services.fresh_member(member)
    valid=next((r for r in notices(member,include_dismissed=True) if r['key']==key and r['stage']==stage),None)
    if valid is None:
        raise ValidationError('이 안내의 일정이나 시점이 바뀌었어요. 새로고침해 주세요.')
    _,created=NoticeDismissal.objects.get_or_create(member=member,notice_key=key,stage=stage)
    return created
