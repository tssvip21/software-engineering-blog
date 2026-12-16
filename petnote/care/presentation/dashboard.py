"""Read-only, purpose-specific summaries shared by Today and the care board."""
from collections import defaultdict
from datetime import timedelta
from urllib.parse import urlencode

from django.db.models import Case, DateTimeField, Exists, F, OuterRef, Subquery, Value, When, Window
from django.db.models.functions import RowNumber
from django.urls import reverse
from django.utils import timezone

from care import services
from care.models import Activity, ModuleSetting, Room
from care.modules import MODULES, SELECTABLE_MODULES, compact, decimal, record_summary
from care.presentation.records import record_cards
from care.services import organization, record_actions, schedule
from care.services.presets import PRESET_MODULES, visible_presets
from care.reporting.history import latest_weight_rows, possible_older_interval, recover_legacy_measurements
from care.reporting.stats import bounds, get_statistics, is_automatic, label_choice
from care.services import local_date, visible_modules


def board_records(member, day=None, *, module=None, configured=None):
    """Load the histories that can affect today's board and its recent records.

    Sleep intervals can cross midnight and weight uses the last measured BCS.
    Inventory previews check historic private supply links before choosing their
    most recent rows. Stock balances use the complete ledger. Other modules need today's rows,
    active timers, their last completion and the latest six visible candidates.
    Full reports and inventory balances use their own complete history queries.
    """
    from care.inventory.supplies import filter_rows, hidden_stock_names, visible_records
    from care.services.schedule import logical_module

    day = day or local_date(member.room)
    allowed = set(visible_modules(member))
    if module is not None:
        allowed = {key for key in allowed if logical_module(key) == logical_module(module)}
    now = timezone.now()
    base = Activity.objects.filter(
        room_id=member.room_id, module__in=allowed, voided=False, occurred_at__lte=now,
    )
    # Eligible activity IDs are gathered with the room/module/time index before
    # loading rows and their authors. The small per-module lookups avoid ranking
    # the room's entire history for every visit to Today or Modules.
    newest = ("-occurred_at", "-created_at", "-id")
    lower, upper = bounds(member.room, day, day)
    private_inventory = "medication" not in visible_modules(member)
    other = base.exclude(module="inventory") if private_inventory else base
    recent_query = other
    # A single module already has an ordered index. For the multi-module board,
    # use a date bound only after proving that it contains six eligible rows.
    if len(allowed) > 1:
        week = lower - timedelta(days=7)
        six_in_week = other.filter(occurred_at__gte=week).order_by().values("pk")[5:6]
        date_floor = Case(
            When(Exists(six_in_week), then=Value(week)),
            default=Subquery(other.order_by("occurred_at").values("occurred_at")[:1]),
            output_field=DateTimeField(),
        )
        recent_query = other.filter(occurred_at__gte=date_floor)
    recent = recent_query.order_by(*newest).values("pk")[:6]

    def ids(query):
        return query.order_by().values("pk")

    candidates = [
        ids(base.filter(occurred_at__gte=lower)),
        ids(base.filter(status="active")),
        ids(Activity.objects.filter(pk__in=Subquery(recent))),
    ]
    anchor = Room.objects.filter(pk=member.room_id).order_by()

    def last_id(query):
        return anchor.annotate(board_id=Subquery(query.order_by(*newest).values("pk")[:1])).values("board_id")

    private_names = None
    if private_inventory and "inventory" in allowed:
        private_names = hidden_stock_names(member)
        stock = visible_records(member, base.filter(module="inventory"), hidden_names=private_names)
        # Six public rows suffice for a six-row feed, even when this module accounts for the whole feed.
        recent_stock = stock.order_by(*newest).values("pk")[:6]
        candidates.append(ids(Activity.objects.filter(pk__in=Subquery(recent_stock))))
        candidates.append(last_id(stock.filter(status="done")))
    completed = Activity.objects.filter(room_id=member.room_id, status="done", voided=False,
                                        occurred_at__lte=now)
    latest_keys = allowed - ({"inventory"} if private_inventory else set())
    if len(allowed) > 1 and configured is not None:
        configured = set(configured) & latest_keys
        present = ModuleSetting.objects.filter(room_id=member.room_id, key__in=configured).order_by()
        candidates.append(present.annotate(board_id=Subquery(
            completed.filter(module=OuterRef("key")).order_by(*newest).values("pk")[:1]
        )).values("board_id"))
        latest_keys = latest_keys - configured
    for key in sorted(latest_keys):
        candidates.append(last_id(completed.filter(module=key)))

    if "sleep" in allowed:
        candidates.append(ids(base.filter(module="sleep").filter(possible_older_interval(lower))))
    if "weight" in allowed:
        weights = base.filter(module="weight", occurred_at__lt=upper)
        for selected in latest_weight_rows(weights, now):
            candidates.append(anchor.annotate(board_id=Subquery(selected)).values("board_id"))
    board_ids = candidates[0].union(*candidates[1:], all=True)
    rows = filter_rows(member, Activity.objects.filter(pk__in=Subquery(board_ids))
                       .select_related("author", "performer").order_by(*newest), hidden_names=private_names)
    if "weight" in allowed:
        recovered = recover_legacy_measurements(rows, weights.select_related("author", "performer"), now, upper)
        if recovered:
            from care.reporting.module_reports import chronology
            rows = sorted(rows + recovered, key=chronology, reverse=True)
    return rows


def today_tiles(member, cards, records, day=None):
    """A value is never inferred from a completed-but-unmeasured event."""
    day = day or local_date(member.room)
    allowed = set(visible_modules(member))
    grouped = defaultdict(list)
    now = timezone.now()
    for record in records:
        if (record.room_id == member.room_id and record.module in allowed and not record.voided
                and record.occurred_at <= now and (not record.ended_at or record.ended_at <= now)):
            grouped[record.module].append(record)
    lower, upper = bounds(member.room, day, day)
    enriched = []
    for card in cards:
        key = card['spec'].key
        if key not in allowed:
            continue
        all_rows = grouped[key]
        rows = [a for a in all_rows if a.status == 'done' and not is_automatic(a) and lower <= a.occurred_at < upper]
        tile = {'value':'—','unit':'','caption':'오늘 완료한 기록이 없어요','empty':True,'secondary':[]}
        stats = get_statistics(member.room,key,day,day,all_records=all_rows,member=member,for_tile=True)
        if stats['has_data']:
            tile.update(value=stats['primary'],_raw_value=stats.get('_primary_value',stats['primary']),unit='건' if stats['primary_unit']=='회' and key not in ('medication',) else stats['primary_unit'],caption='오늘 · '+stats['primary_label'],empty=False)
        if key == 'weight' and stats.get('measurement_date'):
            measured=stats['measurement_date'];tile['caption']='오늘 마지막 측정' if measured==day else measured.strftime('%m.%d 마지막 측정')
        if key in ('meal','treat') and rows:
            basis=stats.get('nutrition_basis')
            if basis=='mixed':
                tile.update(value='기준별 표시',_raw_value='기준별 표시',unit='',caption='먹은 양과 준 양 열량은 따로 보여요')
                for metric in stats['metrics']:
                    if metric['label'] in ('섭취량 기준 열량','급여량 기준 예상 열량') and metric['value']!='미기록':
                        tile['secondary'].append({'label':'섭취량' if metric['label'].startswith('섭취량') else '급여량 예상','value':metric['value'],'_raw_value':metric.get('_raw_value',metric['value']),'unit':metric['unit']})
            missing=sum(a.nutrition.get('kcal') is None for a in rows)
            if missing and basis and basis!='mixed':tile['caption']+=f' · 열량 모름 {missing}건'
        elif key in ('walk','play','training'):
            missing=sum(a.payload.get('minutes') is None for a in rows)
            if rows and stats['primary_unit']!='분':tile.update(value=str(len(rows)),_raw_value=len(rows),unit='건',caption='오늘 활동 기록 · 시간 없음',empty=False)
            elif missing:tile['caption']+=f' · 시간 없음 {missing}건'
            if key=='walk':
                measured=[a for a in rows if a.payload.get('distance') is not None and a.payload.get('distance_unit') in ('m','km')]
                value=sum((decimal(a.payload['distance'])/(1000 if a.payload['distance_unit']=='m' else 1) for a in measured),decimal(0)) if measured else None
                tile['secondary'].append({'label':'걸은 거리' if len(measured)==len(rows) else '입력한 거리만','value':compact(value) if value is not None else '—','_raw_value':value,'unit':'km','note':f'거리 없음 {len(rows)-len(measured)}건' if rows and len(measured)!=len(rows) else '거리 없음' if not measured else ''})
            elif key=='training' and rows:
                tracked=[a for a in rows if a.payload.get('attempts') is not None and a.payload.get('successes') is not None]
                skills={a.payload.get('skill','') for a in tracked}
                if len(skills)==1:
                    attempted=sum(decimal(a.payload['attempts']) for a in tracked);success=sum(decimal(a.payload['successes']) for a in tracked)
                    tile['secondary'].append({'label':next(iter(skills))+' · 성공/시도','value':compact(success)+'/'+compact(attempted),
                                              'unit':'회', 'ratio':{'numerator':success, 'denominator':attempted}})
        elif key=='water' and rows and stats['primary_unit']!='ml':
            tile['caption']='오늘 물 교체·보충'
        elif key=='medication' and rows:
            skipped=sum(a.payload.get('result')=='skipped' for a in rows);tile['caption']=f'오늘 투약 · 못 한 기록 {skipped}건'
        elif key=='observation' and rows:
            different=sum(a.payload.get('condition')=='different' for a in rows);tile['caption']=f'오늘 관찰 · 평소와 다름 {different}건'
        elif key=='environment' and rows:
            last=max(rows,key=lambda a:(a.occurred_at,a.created_at,str(a.pk)));tile['caption']=label_choice(key,'metric',last.payload.get('metric'))+' · '+last.payload.get('location','기본 공간')
            tile['value']=compact(last.payload.get('value'));tile['_raw_value']=last.payload.get('value');tile['unit']=label_choice(key,'unit',last.payload.get('unit'))
        elif key=='inventory' and stats['breakdown']:
            items=stats['breakdown'];tile['caption']='지금 남은 양'
            if len(items)==1:tile.update(value=items[0]['value'],_raw_value=items[0].get('_raw_value',items[0]['value']),unit=items[0]['unit'],caption=items[0]['label']+' · '+items[0]['note'])
        elif key=='shedding':
            active=[a for a in all_rows if a.status=='active' and a.occurred_at < upper]
            if active:tile.update(value=str(len(active)),_raw_value=len(active),unit='건',caption='진행 중',empty=False)
        if stats.get('automatic_count'):
            if tile['empty']:
                tile.update(value=str(stats['automatic_count']),_raw_value=stats['automatic_count'],unit='건',caption='자동 기록 · 확인 전',empty=False)
            else:
                tile['secondary'].append({'label':'자동 기록 · 확인 전','value':str(stats['automatic_count']),'unit':'건'})
        from care.reporting.display_values import decorate_tile
        decorate_tile(tile,key)
        enriched.append({**card,'tile':tile})
    return enriched


def latest_module_records(member):
    from care.inventory.supplies import visible_records
    from care.services.record_visibility import shared_record

    scoped = Activity.objects.filter(room_id=member.room_id, module__in=visible_modules(member),
                                     voided=False, status="done", occurred_at__lte=timezone.now())
    newest = [F(key).desc() for key in ("occurred_at", "created_at", "id")]
    rows = scoped.order_by().annotate(position_in_module=Window(
        expression=RowNumber(), partition_by=[F("module")], order_by=newest)).filter(position_in_module=1)
    result = {}
    for row in rows:
        if row.module == "inventory" and "medication" not in visible_modules(member):
            row = visible_records(member, scoped.filter(module="inventory")).order_by(*newest).first()
            if row is None:
                continue
        row = shared_record(member, row)
        result[row.module] = {"text": record_summary(row.module, row.payload) + (" · 자동 기록" if is_automatic(row) else ""),
                              "at": row.occurred_at}
    return result


def statistics_periods(room,module,selected_start,selected_end):
    today=local_date(room);root=reverse('statistics',args=[room.pk,module]);periods=[]
    for days,label in [(7,'최근 7일'),(30,'최근 30일'),(90,'최근 90일')]:
        start=today-timedelta(days=days-1)
        periods.append({'label':label,'url':root+'?'+urlencode({'start':start.isoformat(),'end':today.isoformat()}),'selected':selected_start==start and selected_end==today})
    return periods


def module_board_tiles(member,rows):
    day=local_date(member.room)
    records=board_records(member,day)
    return {card['spec'].key:card['tile'] for card in today_tiles(member,rows,records,day)}


def board_data(member, *, module=None, enabled_only=False, pinned_only=False):
    from care.reporting.display_values import decorate_tile

    room = member.room
    allowed = set(services.visible_modules(member))
    if module is not None:
        allowed = {key for key in allowed if schedule.logical_module(key) == schedule.logical_module(module)}
    day = services.local_date(room)
    all_settings = services.read_module_settings(room)
    settings_rows = [
        {
            'spec': MODULES[setting.key], 'enabled': setting.enabled, 'pinned': setting.pinned,
            'category': organization.CATEGORY_OF[setting.key],
        }
        for setting in all_settings
        if setting.key in allowed and setting.key in SELECTABLE_MODULES
        and (not (enabled_only or pinned_only) or setting.enabled)
        and (not pinned_only or setting.pinned)
    ]
    presets_by_module = defaultdict(list)
    presets = visible_presets(member).filter(active=True, module__in=[row['spec'].key for row in settings_rows]).select_related('product')
    for preset in presets:
        presets_by_module[preset.module].append(preset)

    records = board_records(member, day, module=module, configured=[setting.key for setting in all_settings])
    completed = defaultdict(list)
    for record in records:
        if record.status == 'done':
            completed[schedule.logical_module(record.module)].append(record)

    aliases = defaultdict(list)
    for source in sorted(allowed):
        target = schedule.logical_module(source)
        if source != target:
            aliases[target].append(source)
    cards = today_tiles(member, settings_rows, records, day)
    for card in cards:
        key = card['spec'].key
        card['today_aliases'] = aliases.get(key, ())
        history = completed[key]
        latest = history[0] if history else None
        card['latest'] = {'text': record_summary(latest.module, latest.payload), 'at': latest.occurred_at} if latest else None
        tile = card['tile']
        if key in ('hygiene', 'observation'):
            count = sum(timezone.localdate(record.occurred_at) == day for record in history)
            if count:
                tile.update(value=str(count), _raw_value=count, unit='건', caption='오늘 남긴 기록', empty=False)
        if tile['empty'] and key in ('toilet', 'shedding', 'hygiene', 'cleaning'):
            tile.update(value='0', _raw_value=0, unit='건', caption='오늘 기록', empty=False)
        decorate_tile(tile, key)

        presets = presets_by_module[key]
        default = next((preset for preset in presets if preset.is_default), None)
        timer = key in record_actions.TIMERS
        has_presets = key in PRESET_MODULES
        label = '기록'
        if timer:
            label = '시작'
        elif key == 'water' and default is None:
            label = '물 교체'
        elif key in ('toilet', 'shedding'):
            label = '기록 +1'
        entry_url = reverse('record_entry', args=[room.pk, key])
        review = key == 'medication'
        quick_url = entry_url + '?' + urlencode({'preset': default.pk}) if review and default else entry_url
        repeat_url = None
        if key in ('meal', 'treat') and not default and latest and not is_automatic(latest) and latest.payload.get('quantity'):
            repeat_url = entry_url + '?' + urlencode({'reuse': latest.pk})
        card.update(
            entry_url=entry_url, review_preset=review, repeat_url=repeat_url,
            presets=presets, default_preset=default, is_timer=timer, has_presets=has_presets,
            instant=(bool(default) and not review) or key in record_actions.QUICK_WITHOUT_PRESET or timer,
            action_label=label, quick_url=quick_url,
            preset_url=reverse('record_presets', args=[room.pk, key]) if has_presets else None,
        )
    return cards, records


def schedule_context(member, *, day=None):
    day = day or services.local_date(member.room)
    entries = schedule.opportunities(member, day, day)
    rows=sorted(entries,key=lambda x:(x['done'] or x['skipped'],x['at'],x['name']))
    active=[x for x in rows if not x['paused']]
    return {'schedule_entries':rows,'schedule_pending':[x for x in rows if not x['done']],
            'schedule_completed':[x for x in rows if x['done']],
            'notices':schedule.notices(member, entries=entries),'schedule_day':day,
            'schedule_changes_at':schedule.next_schedule_change(member.room, day, entries),
            'schedule_done':sum(x['done'] for x in active),'schedule_total':len(active),
            'schedule_remaining':sum(not x['done'] and not x['skipped'] for x in active)}


def today_context(member):
    room = member.room
    day = services.local_date(room)
    cards, records = board_data(member, pinned_only=True)
    chosen=[c for c in cards if c['enabled'] and c['pinned']]
    ongoing=record_cards((a for a in records if a.status=='active'), member)
    agenda = schedule_context(member, day=day)
    total = agenda['schedule_total']
    done = len(agenda['schedule_completed'])
    assigned_notices = {notice["resource_id"]: notice for notice in agenda["notices"] if notice["resource_type"] == "routine"}
    for row in agenda['schedule_pending']:
        if row['due'] and not row['skipped'] and not row['activity']:
            row['personal_notice'] = assigned_notices.pop(row['routine_id'], None)
        row['late'] = row['due'] and not row['skipped'] and not row['activity']
    overdue = [notice for notice in agenda['notices'] if notice['stage'] == 'overdue']
    upcoming = [notice for notice in agenda['notices'] if notice['stage'] != 'overdue' and notice['resource_type'] != 'routine']
    latest = next((record for record in records if record.status == 'done'), None)
    return {
        **agenda,
        'overdue_notices': overdue, 'upcoming_notices': upcoming,
        'latest_record': record_cards([latest], member)[0] if latest else None,
        'open_routines': agenda['schedule_remaining'],
        'title': room.name + '의 오늘', 'active_tab': 'today', 'day': day,
        'cards': chosen, 'ongoing': ongoing, 'live_page': True,
        'recent': record_cards(records[:6], member),
        'today_count': sum(record.status == 'done' and timezone.localdate(record.occurred_at) == day for record in records),
        'routine_total': total, 'routine_done': done,
        'routine_progress': round(done / total * 100, 2) if total else 0,
    }
