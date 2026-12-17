"""Typed, descriptive statistics over authorized records.

Every number has a unit, time window, denominator and evidence IDs. No missing
measurement becomes zero. No app score, causal effect, diagnosis or treatment is
inferred. Observed-day averages describe the user's records, not all-day sensing.
"""
import hashlib
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import Decimal
from statistics import median
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from django.urls import reverse
from django.utils import timezone

from care.inventory.ledger import display_quantity, ledger, period_movement
from care.services.schedule import completion_summary, logical_module

from .. import breeds, services
from . import periods
from .change import direction
from ..breeds import reference_for
from ..models import Activity
from ..modules import FOOD_NAMES, MODULES, SELECTABLE_MODULES, compact, signed_stat_text as signed, stat_text
from .comparisons import reference_geometry
from .stats import bounds, union_seconds
from .observations import completed_interval, measured_water_ml, value, walk_distance_km

ZERO = Decimal(0)
COMPARISON_MODULES = ('weight', 'walk', 'meal', 'treat', 'drink', 'play', 'training', 'sleep', 'environment')
MASS = {'g':Decimal(1),'kg':Decimal(1000),'oz':Decimal('28.349523125')}
WEIGHT = {**MASS,'lb':Decimal('0.45359237')*1000}


@dataclass(frozen=True)
class Definition:
    key: str
    module: str
    name: str
    unit: str
    aggregation: str = 'mean'
    delta_mode: str = 'relative'
    basis: str = '기록한 날의 평균'
    description: str = ''


def weight_kg(row):
    amount = value(row.payload.get('weight'))
    unit = row.payload.get('unit')
    return amount * WEIGHT[unit] / 1000 if amount and isinstance(unit, str) and unit in WEIGHT else None


def body_condition_score(row):
    score = value(row.payload.get('bcs'))
    return score if score is not None and 1 <= score <= 9 and score == score.to_integral_value() else None


def text(number):
    return stat_text(number) if number is not None else '—'


def differences(before,recent,mode='relative'):
    if before is None or recent is None:
        return {'available':False,'delta':None,'percent':None,'text':'비교할 기록이 더 필요해요','percent_text':'','direction':'missing'}
    delta=recent-before
    percentage=delta/abs(before)*100 if before!=0 and mode=='relative' else None
    ptext=(signed(percentage if percentage and abs(percentage)<Decimal('.1') else percentage.quantize(Decimal('.1')))+'%') if percentage is not None else '이전 값이 0이라 비율은 계산하지 않아요' if mode=='relative' and before==0 else ''
    return {'available':True,'delta':delta,'percent':percentage,'text':signed(delta),'percent_text':ptext,
            'direction':'up' if delta>0 else 'down' if delta<0 else 'same','unit_override':'%p' if mode=='points' else None}


def chronology(row):return row.occurred_at,row.created_at,str(row.pk)


def row_date(row,tz):return row.occurred_at.astimezone(tz).date()


def eligible(records,room_id,allowed,now):
    unique={str(a.pk):a for a in records if a.room_id==room_id and a.module in allowed and not a.voided and a.status=='done'
            and a.occurred_at<=now and (not a.ended_at or a.ended_at<=now)}
    return sorted(unique.values(),key=chronology)


def daily_numeric(rows,extractor,tz,*,reducer='sum'):
    grouped=defaultdict(list)
    for row in rows:grouped[row_date(row,tz)].append(row)
    points=[];partial=[];missing=[];missing_dates=[]
    for day,items in sorted(grouped.items()):
        values=[(a,extractor(a)) for a in items]
        known=[(a,n) for a,n in values if n is not None]
        missing.extend(str(a.pk) for a,n in values if n is None)
        missing_dates.extend(day for a,n in values if n is None)
        if reducer=='last':
            if known:
                a,n=known[-1];points.append({'date':day,'value':n,'ids':[str(a.pk)],'count':1})
            else:partial.append(day)
        elif len(known)==len(values):
            number=sum((n for _,n in known),ZERO)
            if reducer=='mean':number/=len(known)
            points.append({'date':day,'value':number,'ids':[str(a.pk) for a,_ in known],'count':len(known)})
        else:partial.append(day)
    return {'points':points,'partial_days':partial,'missing_ids':missing,'missing_dates':missing_dates,'record_days':set(grouped)}


def sleep_series(rows,tz,lower,upper,now):
    intervals=defaultdict(list);ids=defaultdict(set);missing=[];missing_dates=[];legacy_missing=0
    for row in rows:
        if row.payload.get('_entry_kind')=='schedule':continue
        interval = completed_interval(row, now)
        if interval is None:
            # Unmeasured legacy rests have no known end. Keep their quality
            # count while excluding them from dates, minutes and record IDs.
            if value(row.payload.get('minutes')) != 0 and row.occurred_at < upper:
                missing.append(str(row.pk))
                if row.occurred_at < lower:
                    legacy_missing += 1
                else:
                    missing_dates.append(row.occurred_at.astimezone(tz).date())
            continue
        begin, finish = interval
        begin=max(begin,lower.timestamp());finish=min(finish,upper.timestamp())
        if finish<=begin:continue
        day=datetime.fromtimestamp(begin,tz).date()
        while datetime.combine(day,time.min,tz).timestamp()<finish:
            left=datetime.combine(day,time.min,tz).timestamp();right=datetime.combine(day+timedelta(days=1),time.min,tz).timestamp()
            a,b=max(left,begin),min(right,finish)
            if b>a:intervals[day].append((a,b));ids[day].add(str(row.pk))
            day+=timedelta(days=1)
    return {'points':[{'date':d,'value':union_seconds(values)/60,'ids':sorted(ids[d]),'count':len(ids[d])} for d,values in sorted(intervals.items())],
            'partial_days':[],'missing_ids':missing,'missing_dates':missing_dates,'legacy_missing_records':legacy_missing,'record_days':set(intervals)}


def metric(definition,series,p,root):
    start,end,previous_start,previous_end=p.start,p.end,p.previous_start,p.previous_end
    def period(lo,hi):
        pts=[p for p in series['points'] if lo<=p['date']<=hi]
        total=sum((p['value'] for p in pts),ZERO) if pts else None
        if definition.aggregation=='sum':number=total
        elif definition.aggregation=='latest':number=pts[-1]['value'] if pts else None
        else:number=total/len(pts) if pts else None
        query={'module':definition.module,'state':'done','start':lo.isoformat(),'end':hi.isoformat()}
        return {'start':lo,'end':hi,'value':number,'text':text(number),'total':total,'total_text':text(total),
                'observed_days':len(pts),'recorded_days':sum(lo<=d<=hi for d in series['record_days']),
                'records':sum(p['count'] for p in pts),'partial_days':sum(lo<=d<=hi for d in series['partial_days']),
                'values':pts,'ids':list(dict.fromkeys(i for p in pts for i in p['ids'])),'url':root+'?'+urlencode(query)}
    before,recent=period(previous_start,previous_end),period(start,end)
    change=differences(before['value'],recent['value'],definition.delta_mode)
    # Same rule as the overview cards: no difference or rate from too few recorded days.
    if change['available'] and definition.aggregation!='latest' and not (
            periods.enough_days(before['observed_days'],p.previous_length) and periods.enough_days(recent['observed_days'],p.length)):
        change={**change,'available':False,'direction':'missing','reason':'기록한 날이 적어요',
                'text':'기록한 날이 적어요','percent_text':''}
    if change['available'] and change['delta'] and before['text']==recent['text']:
        precision=max(3,min(12,1-abs(change['delta']).adjusted()))
        for side in (before,recent):side['text']=format(side['value'].quantize(Decimal(1).scaleb(-precision)),'f').rstrip('0').rstrip('.')
    low_sample=min(before['observed_days'],recent['observed_days'])<3
    note=definition.description
    if definition.aggregation=='mean':note+=' 기록한 날끼리 평균을 내요.'
    if low_sample and change['available']:note+=' 기록한 날이 적어 값 하나에도 차이가 크게 달라질 수 있어요.'
    if before['partial_days'] or recent['partial_days']:note+=' 값이 없는 날은 평균에서 뺐어요.'
    difference_days=abs(before['observed_days']-recent['observed_days'])
    if difference_days>p.length/2:note+=' 두 기간의 기록일 수가 많이 달라요.'
    if p.note:note+=' '+p.note
    chosen=[x for x in series['points'] if previous_start<=x['date']<=previous_end or start<=x['date']<=end]
    return {'key':definition.key,'module':definition.module,'name':definition.name,'unit':definition.unit,'basis':definition.basis,
            'aggregation':definition.aggregation,'show_total':definition.module not in ('weight','environment') and definition.aggregation=='mean','before':before,'recent':recent,'change':change,'note':note.strip(),
            'low_sample':low_sample,'has_any':bool(chosen),'values':[{**p,'text':text(p['value']),'recent':p['date']>=start} for p in reversed(chosen)],
            'evidence_url':root+'?'+urlencode({'module':definition.module,'state':'done','start':previous_start.isoformat(),'end':end.isoformat()}),
            'quality':{'missing_records':series.get('legacy_missing_records',0)+sum(previous_start<=d<=previous_end or start<=d<=end for d in series['missing_dates']) if 'missing_dates' in series else len(series['missing_ids']),'partial_days':before['partial_days']+recent['partial_days']},
            'definition':definition}


def mass_amount(row,*,consumed=False):
    p=row.payload;amount=value(p.get('consumed' if consumed else 'quantity'))
    if amount is None:return None
    unit=p.get('unit');factor=MASS.get(unit)
    if factor:return amount*factor
    if unit=='piece':
        grams=value((row.nutrition.get('snapshot') or {}).get('grams_per_piece'))
        if grams and grams>0:return amount*grams
    return None


def food_energy(row,*,consumed=False):
    p=row.payload
    if consumed:
        return value(row.nutrition.get('kcal')) if row.nutrition.get('basis')=='consumed' else None
    if value(p.get('quantity')) is None:return None
    snapshot=row.nutrition.get('snapshot')
    if not snapshot:return None
    return value(services.nutrition_values({**p,'consumed':None},snapshot).get('kcal'))


def build_measurements(room,rows,enabled,p,now, *, screen=False):
    tz=ZoneInfo(room.timezone);lower,upper=bounds(room,p.previous_start,p.end)
    root=reverse('records',args=[room.pk]);result=[]
    # The activity detail and its evidence are keyed by start date. A finished
    # walk must not disappear when viewed as the last day of the current period.
    # eligible() already excludes sessions that have not finished as of now.
    selected = [
        a for a in rows if lower <= a.occurred_at < upper
        and (a.module in ('walk', 'play', 'training') or not a.ended_at or a.ended_at < upper)
    ]
    by_module=defaultdict(list)
    for row in selected:by_module[logical_module(row.module)].append(row)
    def add(defn,data):
        if defn.module in enabled:result.append(metric(defn,data,p,root))
    if 'weight' in enabled:
        add(Definition('weight','weight','평균 체중','kg',description='하루에 여러 번 쟀다면 마지막 값만 써요.'),daily_numeric(by_module['weight'],weight_kg,tz,reducer='last'))
    if 'walk' in enabled:
        walk=by_module['walk']
        add(Definition('walk_minutes','walk','산책 시간','분',description='시간을 적은 날의 산책 합계예요.'),daily_numeric(walk,lambda a:value(a.payload.get('minutes')),tz))
        add(Definition('walk_distance','walk','산책 거리','km',description='거리가 빠졌거나 GPS가 끊긴 날은 거리 비교에서 빼요.'),daily_numeric(walk,walk_distance_km,tz))
    for module in ('meal','treat'):
        if module not in enabled:continue
        data=by_module[module]
        for key,name,unit,extract in [
            ('provided_g','급여량','g',lambda a:mass_amount(a)),('consumed_g','섭취량','g',lambda a:mass_amount(a,consumed=True)),
            ('provided_kcal','급여 기준 예상 열량','kcal',lambda a:food_energy(a)),('consumed_kcal','섭취 열량','kcal',lambda a:food_energy(a,consumed=True))]:
            if screen and key != 'provided_g':
                continue
            series=daily_numeric(data,extract,tz)
            if series['points'] or key=='provided_g':
                add(Definition(module+'_'+key,module,FOOD_NAMES[module]+' '+name,unit,description='같은 단위, 같은 기준의 기록만 써요.'),series)
    if 'drink' in enabled:
        measured=by_module['drink']
        add(Definition('water_measured','drink','음수량','ml',description='직접 잰 기록만 비교해요. 물 교체·보충은 빠져요.'),daily_numeric(measured,measured_water_ml,tz))
    for module in ('play','training'):
        if module not in enabled:continue
        add(Definition(module+'_minutes',module,MODULES[module].name+' 시간','분',description='활동 종류가 바뀌면 시간만으로 비교하기 어려워요.'),daily_numeric(by_module[module],lambda a:value(a.payload.get('minutes')),tz))
    if 'sleep' in enabled:
        add(Definition('sleep_observed','sleep','휴식 시간','분',description='겹친 시간은 한 번만 세고, 자정을 넘기면 날짜별로 나눠요.'),sleep_series([a for a in rows if a.module=='sleep'],tz,lower,upper,now))
    if 'environment' in enabled:
        grouped=defaultdict(list)
        for a in by_module['environment']:grouped[(a.payload.get('metric'),a.payload.get('location') or '기본 공간')].append(a)
        for (kind,location),values in sorted(grouped.items(),key=lambda x:str(x[0])):
            if kind not in ('temperature','humidity','light','ph'):continue
            name,unit={'temperature':('온도','°C'),'humidity':('습도','%'),'light':('조명 시간','시간'),'ph':('수질 pH','pH')}[kind]
            def read(a,kind=kind):
                n=value(a.payload.get('value'),negative=kind=='temperature');u=a.payload.get('unit')
                if n is None:return None
                if kind=='temperature':return (n-32)*Decimal(5)/9 if u=='F' else n if u=='C' else None
                return n if u=={'humidity':'percent','light':'hours','ph':'ph'}.get(kind) else None
            id_=hashlib.sha256((str(kind)+'\0'+location).encode()).hexdigest()[:12]
            series=daily_numeric(values,read,tz,reducer='last' if kind=='ph' else 'mean')
            add(Definition('environment_'+id_,'environment',name+' · '+location,unit,
                aggregation='latest' if kind=='ph' else 'mean',delta_mode='points' if kind=='humidity' else 'absolute',
                basis='각 기간의 마지막 측정' if kind=='ph' else '측정일 평균 · 같은 위치',
                description='pH는 같은 위치의 값끼리만 비교해요.' if kind=='ph' else '같은 위치, 같은 항목의 값끼리 비교해요.'),series)
    return result,by_module


def training_rates(rows,p,room):
    tz=ZoneInfo(room.timezone);groups=defaultdict(list);start,end,old_start=p.start,p.end,p.previous_start
    for a in rows:
        if a.module!='training' or not (old_start<=row_date(a,tz)<=p.previous_end or start<=row_date(a,tz)<=end):continue
        skill=' '.join(str(a.payload.get('skill') or '').split())
        if skill:groups[skill].append(a)
    result=[]
    for skill,items in sorted(groups.items()):
        def period(lo,hi):
            chosen=[a for a in items if lo<=row_date(a,tz)<=hi];known=[]
            for a in chosen:
                attempts=value(a.payload.get('attempts'));successes=value(a.payload.get('successes'))
                if attempts and successes is not None and successes<=attempts:known.append((a,attempts,successes))
            attempts=sum((n for _,n,_ in known),ZERO);successes=sum((n for _,_,n in known),ZERO)
            return {'attempts':text(attempts),'successes':text(successes),'value':successes/attempts*100 if attempts else None,
                    'text':text(successes/attempts*100) if attempts else '—','records':len(known),'unknown':len(chosen)-len(known),
                    'ids':[str(a.pk) for a,_,_ in known]}
        before=period(old_start,p.previous_end);recent=period(start,end)
        result.append({'skill':skill,'before':before,'recent':recent,'change':differences(before['value'],recent['value'],'points')})
    return result


def counted_modules(room,rows,enabled,p):
    tz=ZoneInfo(room.timezone);start,end,previous_start=p.start,p.end,p.previous_start;groups=defaultdict(list)
    for a in rows:
        key=logical_module(a.module)
        if key in enabled and previous_start<=row_date(a,tz)<=end:groups[key].append(a)
    out=[]
    names={'water':'교체·보충','toilet':'배변','shedding':'탈피·털갈이 관찰','hygiene':'관리 완료','cleaning':'청소 완료',
           'medication':'알림·투약 기록','veterinary':'진료·접종 완료','observation':'특이사항 메모','sleep':'휴식 알림 확인'}
    for key,label in names.items():
        if key not in enabled:continue
        items=groups[key]
        if key=='water':items=[a for a in items if a.payload.get('kind') in ('replace','refill')]
        if key=='sleep':items=[a for a in items if a.payload.get('_entry_kind')=='schedule']
        before=[a for a in items if row_date(a,tz)<=p.previous_end];recent=[a for a in items if row_date(a,tz)>=start]
        last_items=before+recent
        selector={'water':'kind','toilet':'kind','shedding':'kind','hygiene':'task','cleaning':'target','medication':'result','veterinary':'kind','observation':'category','sleep':'kind'}[key]
        categories=Counter('rest' if key=='sleep' else str(a.payload.get(selector) or '구분 없음') for a in recent)
        choices={f.key:dict(f.choices) for f in MODULES[key].fields}
        breakdown=[{'label':choices.get(selector,{}).get(name,name),'count':n} for name,n in categories.most_common()]
        out.append({'module':key,'name':label,'before':len(before),'recent':len(recent),'delta':len(recent)-len(before),
                    'days':len({row_date(a,tz) for a in recent}),'breakdown':breakdown,'has_data':bool(before or recent),
                    'last':max((a.occurred_at for a in last_items),default=None),
                    'url':reverse('records',args=[room.pk])+'?'+urlencode({'modules':','.join(k for k in MODULES if logical_module(k)==key),'state':'done','start':start.isoformat(),'end':end.isoformat()}),
                    'note':'남긴 기록 횟수예요.'})
    return out


def inventory_report(room,rows,p,cutoff=None):
    start,end=p.start,p.end
    end_at=bounds(room,end,end)[1]-timedelta(microseconds=1)
    report=ledger([a for a in rows if a.module in ('inventory','meal','treat','medication','hygiene','cleaning')],until=end_at)
    lower,upper=bounds(room,start,end);previous_lower,previous_upper=bounds(room,p.previous_start,p.previous_end)
    if cutoff is not None:
        previous_upper = cutoff + timedelta(microseconds=1)
    output=[]
    for item in report['items']:
        current=period_movement(item,lower,upper);previous=period_movement(item,previous_lower,previous_upper)
        shown,unit=display_quantity(item['balance'],item['unit'],prefer_large=item['unit'] in ('g','ml'))
        used,shown_unit=display_quantity(current['used'],item['unit'],prefer_large=item['unit'] in ('g','ml'))
        old_used,_=display_quantity(previous['used'],item['unit'],prefer_large=item['unit'] in ('g','ml'))
        linked,_=display_quantity(current['linked_used'],item['unit'],prefer_large=item['unit'] in ('g','ml'))
        factor=Decimal(1000) if item['unit'] in ('g','ml') else Decimal(1)
        output.append({**item,'shown':shown,'display_unit':unit,'used':used,'previous_used':old_used,'linked_used':linked,
                       'period':current,'previous_period':previous,'change':differences(previous['used']/factor,current['used']/factor),
                       'threshold':text(item['minimum']/factor) if item['minimum'] is not None else None,
                       'url':reverse('statistics',args=[room.pk,'inventory'])+'?'+urlencode({'start':start.isoformat(),'end':end.isoformat()})})
    return {'items':output,'issues':report['issues']}


def expense_report(room,rows,p):
    start,end=p.start,p.end
    tz=ZoneInfo(room.timezone);old_start=p.previous_start;values=defaultdict(lambda:{'before':ZERO,'recent':ZERO,'before_records':0,'recent_records':0,'categories':Counter()})
    for a in rows:
        if a.module!='expense' or not (old_start<=row_date(a,tz)<=p.previous_end or start<=row_date(a,tz)<=end):continue
        n=value(a.payload.get('amount'));unit=a.payload.get('currency')
        if n is None or unit not in ('KRW','USD','EUR','JPY','CNY'):continue
        side='recent' if row_date(a,tz)>=start else 'before';group=values[unit];group[side]+=n;group[side+'_records']+=1
        if side=='recent':group['categories'][a.payload.get('category','other')]+=n
    return [{'currency':unit,'before':text(v['before']),'recent':text(v['recent']),'before_records':v['before_records'],'recent_records':v['recent_records'],
             'change':differences(v['before'],v['recent']),'categories':[{'name':k,'value':text(n)} for k,n in v['categories'].items()]} for unit,v in sorted(values.items())]


def context_notes(room,rows,start,end):
    tz=ZoneInfo(room.timezone)
    return [{'date':a.occurred_at,'text':str(a.payload.get('detail') or a.note or '내용 없는 이전 기록')[:500],
             'source':'이전 생활 변화' if a.module=='reproduction' else '특이사항 메모',
             'structured_observation':a.payload.get('condition')=='different',
             'url':reverse('record_detail',args=[room.pk,a.pk])} for a in reversed(rows) if a.module in ('observation','reproduction') and start<=row_date(a,tz)<=end][:20]


def weight_observations(rows):
    """Read independent weight and BCS values from chronological, observed rows."""
    measured = []
    latest_bcs = None
    for row in rows:
        if row.module != 'weight':
            continue
        kg = weight_kg(row)
        if kg is not None:
            measured.append((row, kg))
        if row.payload.get('bcs') is None:
            continue
        score = body_condition_score(row)
        if score is not None:
            latest_bcs = (row, int(score), kg)
    return measured, latest_bcs


def weight_benchmarks(room, measured, scored, start, end):
    """Use one measurement per local day. External values never enter personal trends."""
    zone = ZoneInfo(room.timezone)
    daily = {}
    for row, kg in measured:
        day = row_date(row, zone)
        if start <= day <= end:
            daily[day] = (row, kg)
    center = median([kg for _, kg in daily.values()]) if daily else None
    period = {
        'start': start.isoformat(), 'end': end.isoformat(), 'measurement_days': len(daily),
        'median_kg': float(center) if center is not None else None, 'median_text': text(center),
        'evidence_ids': [str(row.pk) for row, _ in daily.values()],
    }
    recent = [
        {"id": str(row.pk), "occurred_at": row.occurred_at.astimezone(zone).isoformat(),
         "date": row_date(row, zone).isoformat(), "weight_kg": float(kg),
         "in_period": start <= row_date(row, zone) <= end}
        for row, kg in measured[-3:]
    ]
    recent_change = {"delta_kg": None, "interval_days": None, "three_day_direction": None}
    if len(recent) >= 2:
        previous, latest = measured[-2:]
        recent_change["delta_kg"] = float(latest[1] - previous[1])
        recent_change["interval_days"] = (row_date(latest[0], zone) - row_date(previous[0], zone)).days
    if len(recent) == 3 and len({entry["date"] for entry in recent}) == 3:
        first, middle, last = (kg for _, kg in measured[-3:])
        # Three readings within the weight limit (change.py) are the same weight.
        if direction(first, last, "kg") == "unchanged":
            recent_change["three_day_direction"] = "unchanged"
        elif first < middle < last:
            recent_change["three_day_direction"] = "increase"
        elif first > middle > last:
            recent_change["three_day_direction"] = "decrease"
        else:
            recent_change["three_day_direction"] = "mixed"
    latest = None
    if measured:
        row, kg = measured[-1]
        latest = {'value': kg, 'date': row_date(row, zone)}
    reference = reference_geometry(reference_for(room, latest))
    if room.species not in ('dog', 'cat'):
        reference['message'] = '이 동물은 내 측정 기록끼리 비교해요.'
    # Only expose the selected profile's applicable ranges and study subgroup.
    # The entire catalogue entry may contain other sexes or growth stages.
    external = {k: reference.get(k) for k in ('available', 'message', 'low_text', 'high_text',
                'checked', 'kind', 'region_label', 'sex_label', 'frame_label', 'frame_origin_label', 'source', 'url')}
    external['low_kg'] = float(reference['low']) if reference.get('available') else None
    external['high_kg'] = float(reference['high']) if reference.get('available') else None
    external['frame_classification'] = reference.get('frame_classification')
    external['breed_name'] = (reference.get('breed') or {}).get('ko', '')
    breed = breeds.catalogue().get(getattr(room, 'breed_key', '')) or {}
    external['region'] = (breed.get('reference') or {}).get('region') if reference.get('available') else None
    external['profile'] = {'species': room.species, 'breed_key': getattr(room, 'breed_key', ''),
                           'maturity': room.maturity, 'sex': room.sex, 'size': room.size,
                           'size_origin': getattr(room, 'size_origin', '')}
    automatic_frame = bool(room.size and getattr(room, 'size_origin', '') == 'auto')
    external['frame_source_url'] = (breed.get('frame_url') or (breed.get('reference') or {}).get('url')) if automatic_frame else None
    guide = reference.get('frame_guide')
    external['frame_guide'] = None if not guide else {
        **{key: guide.get(key) for key in ('group_label', 'source', 'url', 'checked')},
        'low_kg': float(guide['low_kg']), 'high_kg': float(guide['high_kg']),
        'low_text': compact(guide['low_kg']), 'high_text': compact(guide['high_kg']),
    }
    obs = reference.get('observation')
    external['observation'] = None if not obs else {
        **{k: obs.get(k) for k in ('statistic', 'statistic_label', 'n', 'population', 'region', 'sex', 'source', 'url', 'caveat', 'checked', 'observed_period')},
        'value_kg': float(obs['value_kg']), 'value_text': compact(obs['value_kg']),
        'region_label': '국내 연구' if obs.get('region') == 'KR' else '해외 연구' if obs.get('region') else '',
    }
    bcs = None
    if scored and room.species in ('dog', 'cat'):
        row, score, kg = scored
        day = row_date(row, zone)
        assessor = row.payload.get('bcs_by')
        low, high = (4, 5) if room.species == 'dog' else (5, 5)
        bcs = {
            'score': score, 'date': day.isoformat(), 'record_id': str(row.pk),
            'assessor': {'vet': '수의사 평가', 'guardian': '보호자 관찰'}.get(assessor, '평가자 없음')
                         if isinstance(assessor, str) else '평가자 없음',
            'low': low, 'high': high, 'label': '참고 범위 안' if low <= score <= high
                   else '참고 범위보다 낮음' if score < low else '참고 범위보다 높음',
            'segments': [{'number': i, 'selected': i == score, 'reference': low <= i <= high} for i in range(1, 10)],
            'source': 'WSAVA 체형 점수표', 'source_url': 'https://wsava.org/global-guidelines/global-nutrition-guidelines/',
            'url': reverse('record_detail', args=[room.pk, row.pk]),
        }
        assessed = (breeds.assessed_weight_reference(room, kg, score, assessor, day, today=services.local_date(room),
                                                   adult_at_visit=row.payload.get('bcs_adult'))
                    if kg is not None and assessor == 'vet' and 6 <= score <= 8 else None)
        if assessed:
            bcs['assessed_range'] = {'low_kg': float(assessed['low']), 'high_kg': float(assessed['high']),
                                     'low_text': compact(assessed['low']), 'high_text': compact(assessed['high']),
                                     'source': assessed['source'], 'url': assessed['url'], 'weight_text': compact(kg)}
    return {'period': period, 'recent_measurements': recent, 'recent_change': recent_change, 'external': external, 'bcs': bcs}, reference


def latest_weight_context(room,rows,enabled,start,end):
    if 'weight' not in enabled:return {}
    upper=bounds(room,start,end)[1]
    rows=[a for a in rows if a.occurred_at<upper and (a.payload.get('_provenance') or {}).get('source')!='automatic']
    weights, scored = weight_observations(rows)
    benchmarks, ref = weight_benchmarks(room, weights, scored, start, end)
    output = {'weight_reference': ref, 'weight_enabled': True, 'weight_benchmarks': benchmarks}
    if benchmarks['bcs']:
        output['bcs_card'] = {**benchmarks['bcs'], 'date': scored[0].occurred_at}
    if not weights:
        return output
    latest,n=weights[-1];previous,old=weights[-2] if len(weights)>1 else (None,None)
    latest_day=row_date(latest,ZoneInfo(room.timezone))
    output.update(latest_weight={'text':text(n),'date':latest.occurred_at,'url':reverse('record_detail',args=[room.pk,latest.pk])},
                  previous_weight={'text':text(old),'date':previous.occurred_at} if previous else None,
                  latest_weight_change=differences(old,n))
    if previous:
        interval=[a for a in rows if previous.occurred_at<a.occurred_at<=latest.occurred_at]
        facts=[]
        for module in ('meal','treat','walk','play','training'):
            if module not in enabled:continue
            selected=[a for a in interval if a.module==module]
            if not selected:continue
            extract=(lambda a:mass_amount(a)) if module in ('meal','treat') else (lambda a:value(a.payload.get('minutes')))
            numbers=[extract(a) for a in selected];known=[v for v in numbers if v is not None]
            facts.append({'module':module,'name':MODULES[module].name,'value':text(sum(known,ZERO)) if known else '—','_raw_value':sum(known,ZERO) if known else None,'unit':'g 급여' if module in ('meal','treat') else '분',
                          'records':len(selected),'missing':len(numbers)-len(known)})
        output['weight_interval']={'start':previous.occurred_at,'end':latest.occurred_at,'facts':facts,
            'notes':context_notes(room,interval,previous.occurred_at.astimezone(ZoneInfo(room.timezone)).date(),latest_day) if 'observation' in enabled else [],
            'message':'두 측정 사이에 남긴 기록이에요.'}
    return output


def relationships(metrics,enabled,notes,inventory,weight):
    lookup={m['key']:m for m in metrics};result=[]
    # Both sides have values; too few recorded days still lists the facts but keeps the relation unavailable.
    def paired(m):return m['change']['available'] or m['change'].get('reason')=='기록한 날이 적어요'
    def choose(keys):return next((lookup[k] for k in keys if k in lookup and paired(lookup[k])),None)
    def ready(m):return m and m['change']['available'] and min(m['before']['observed_days'],m['recent']['observed_days'])>=3
    def fact(m):return {'key':m['key'], 'module':m['module'], 'previous_observed_days':m['before']['observed_days'], 'current_observed_days':m['recent']['observed_days'], 'name':m['name'],'before':m['before']['text'],'recent':m['recent']['text'],'before_value':m['before']['value'],'recent_value':m['recent']['value'],'unit':m['unit'],'url':m['evidence_url'],'coverage':f"이전 {m['before']['observed_days']}일 · 최근 {m['recent']['observed_days']}일"}
    weight_metric=lookup.get('weight')
    food=choose(['meal_consumed_kcal','meal_provided_kcal','meal_provided_g']);treat=choose(['treat_consumed_kcal','treat_provided_kcal','treat_provided_g'])
    if 'weight' in enabled and ('meal' in enabled or 'treat' in enabled):
        candidates=[m for m in (weight_metric,food,treat) if m and paired(m)]
        sufficient=bool(ready(weight_metric) and (ready(food) or ready(treat)))
        result.append({'key':'food-weight','title':'체중과 급여 기록을 함께 보기','available':sufficient,'facts':[fact(m) for m in candidates],
                       'message':'같은 두 기간의 수치예요. 급여량과 섭취량, 프리셋이 바뀐 날을 함께 보세요.' if sufficient else '함께 비교할 기록이 아직 적어요. 최근 두 체중 측정 사이의 기록은 체중 항목에서 볼 수 있어요.',
                       'action':'급여 프리셋과 기록을 함께 확인해 보세요.',
                       'source':'AAHA 2021 영양 평가: 체중·식이·활동 맥락을 함께 확인','source_url':'https://www.aaha.org/resources/2021-aaha-nutrition-and-weight-management-guidelines/screening-evaluation/'})
    activity=[lookup[k] for k in ('walk_minutes','play_minutes','training_minutes') if k in lookup and paired(lookup[k])]
    if 'weight' in enabled and activity:
        candidates=([weight_metric] if weight_metric and paired(weight_metric) else [])+activity
        result.append({'key':'activity-weight','title':'체중과 활동 기록','available':bool(ready(weight_metric) and any(ready(m) for m in activity)),
                       'facts':[fact(m) for m in candidates],'message':'같은 기간의 체중과 활동을 나란히 보여 드려요.',
                       'action':'기록이 빠진 날이나 활동 종류가 바뀌었는지 확인해 주세요.'})
    rest=lookup.get('sleep_observed')
    if rest and activity:
        result.append({'key':'activity-rest','title':'활동과 관찰한 휴식','available':bool(ready(rest) and any(ready(m) for m in activity)),
                       'facts':[fact(m) for m in activity+([rest] if rest['change']['available'] else [])],
                       'message':'직접 확인한 휴식만 보여 드려요.',
                       'action':'관찰한 시간대가 다르면 휴식 시간을 그대로 비교하기 어려워요.'})
    water=lookup.get('water_measured');env=[m for m in metrics if m['module']=='environment' and m['has_any']]
    if water and env:
        candidates=[m for m in [water]+env[:2] if m['change']['available']]
        sets=[{p['date'] for p in m['values']} for m in candidates]
        overlap=len(set.intersection(*sets)) if len(sets)>1 else 0
        result.append({'key':'water-environment','title':'실측 음수량과 환경 기록','available':overlap>=3 and all(ready(m) for m in candidates),
                       'facts':[fact(m) for m in candidates],'message':f'둘 다 기록한 날은 {overlap}일이에요.',
                       'action':'측정 위치와 방법이 같았는지 확인해 보세요.'})
    if inventory.get('items') and any(m in enabled for m in ('meal','treat')):
        linked=[i for i in inventory['items'] if i['period']['linked_used'] or i['period']['unknown']]
        if linked:result.append({'key':'food-stock','title':'급여에서 연결된 재고 소비','available':True,'facts':[],
            'message':' · '.join(f"{i['name']}: 급여 연결 사용 {i['linked_used']} {i['display_unit']}" for i in linked[:4]),
            'action':'준 양만큼 재고에서 빠져요.'})
    if notes:result.append({'key':'note-context','title':'변화 시기의 특이사항','available':True,'facts':[],
        'message':f'이 기간에 남긴 메모 {len(notes)}개예요.',
        'action':'같은 시기에 있었던 일이에요.'})
    return result



def period_fields(p):
    return {'previous_start':p.previous_start,'previous_end':p.previous_end,'mode':p.mode,
            'current_name':p.current_name,'previous_name':p.previous_name,'period_note':p.note,
            'previous_with':periods.with_and(p.previous_name)}


def build_report(member,days=7,*,end=None,records=None,module=None,card_only=False,integrated_only=False,weight_start=None,period_start=None,module_index_only=False,include_schedule=True,now=None,screen=False):
    # A detail page renders one comparison card. Weight keeps the full context
    # because its card includes previous measurements and intervening activity.
    weight_detail = module == 'weight' and card_only
    comparison_only = module is not None and logical_module(module) != 'weight'
    member = services.read_member(member)
    room = member.room
    now = now or timezone.now()
    today = now.astimezone(ZoneInfo(room.timezone)).date()
    try:days=int(days)
    except (ValueError,TypeError):days=7
    if period_start is not None:
        start, end = period_start, end or today - timedelta(days=1)
        days = (end - start).days + 1
        if not 1 <= days <= 366 or end > today:
            raise ValueError("Invalid statistics period")
        p = periods.custom(start, end)
    elif weight_start is not None and weight_detail:
        # Custom date filters can include today. They only display the weight
        # context, so comparison metrics and evidence links are not needed.
        start, end = weight_start, min(end or today, today)
        days = (end - start).days + 1
        p = periods.custom(start, end)
    else:
        if days not in (7,30,90):days=7
        end=min(end or today-timedelta(days=1),today)
        p=periods.period(days,end,today);start=p.start
    allowed=set(services.visible_modules(member))
    enabled={setting.key for setting in services.read_module_settings(room) if setting.enabled and setting.key in allowed and setting.key in SELECTABLE_MODULES}
    enabled&=set(SELECTABLE_MODULES)
    if comparison_only:
        selected = logical_module(module)
        enabled &= {selected}
        allowed = {key for key in allowed if logical_module(key) == selected}
    if records is None:
        modules = {key for key in allowed if logical_module(key) in enabled} if integrated_only else allowed
        query = Activity.objects.filter(room=room,module__in=modules,voided=False,status='done',occurred_at__lte=now).only(
            'id', 'room_id', 'module', 'payload', 'nutrition', 'note', 'status', 'voided',
            'occurred_at', 'created_at', 'ended_at',
        )
        if comparison_only:
            lower, upper = bounds(room, p.previous_start, end)
            if module == 'sleep':
                from .history import sleep_comparison_candidates
                query = query.filter(sleep_comparison_candidates(lower, upper, now))
            else:
                query = query.filter(occurred_at__gte=lower, occurred_at__lt=upper)
        # These calculations never display the author. Keep row data without
        # materializing a joined membership for every historical activity.
        if weight_detail and 'weight' not in enabled:
            records = []
        elif comparison_only:
            records=list(query.order_by('occurred_at','created_at','id'))
        else:
            from .history import report_records
            records=report_records(query, room=room, enabled=enabled, start=start,
                                   end=end, days=(start-p.previous_start).days, now=now, today=today, weight_detail=weight_detail,
                                   integrated_only=integrated_only)
    from care.inventory.supplies import filter_rows
    rows=filter_rows(member,eligible(records,room.pk,allowed,now))
    from .integrated import _integrate_visible_rows
    if integrated_only:
        period = {'start': start, 'end': end, 'days': days, 'enabled': enabled, **period_fields(p)}
        return {**period, 'integrated': _integrate_visible_rows(member, period, rows, now)}
    # Scheduled automatic entries are not observations or completed care.
    # The integrated report presents their provision settings separately.
    observed_rows=[a for a in rows if (a.payload.get('_provenance') or {}).get('source')!='automatic']
    if weight_start is not None and weight_detail:
        from .display_values import decorate_report
        return decorate_report(latest_weight_context(room, observed_rows, enabled, start, end))
    displayed = enabled & {'weight'} if weight_detail else enabled
    cutoff = periods.previous_cutoff(p, now.astimezone(ZoneInfo(room.timezone)))
    compared = periods.comparison_rows(observed_rows, cutoff)
    metrics,grouped=build_measurements(room,compared,displayed,p,now,screen=screen)
    module_cards=[]
    for key in COMPARISON_MODULES:
        if key not in enabled:continue
        subset=[m for m in metrics if m['module']==key]
        if subset:module_cards.append({'key':key,'name':MODULES[key].name,'icon':MODULES[key].icon,'metrics':subset,
                       'has_data':any(m['has_any'] for m in subset),'detail_url':reverse('module',args=[room.pk,key])})
    evidence_root=reverse('statistics_evidence',args=[room.pk])
    for m in metrics:
        base={'metric':m['key'],'days':days,'end':end.isoformat()}
        m['evidence_url']=evidence_root+'?'+urlencode({**base,'period':'all'})
        for side in ('before','recent'):
            m[side]['url']=evidence_root+'?'+urlencode({**base,'period':side})
    if comparison_only or weight_detail:
        from .display_values import decorate_report
        weight = latest_weight_context(room,observed_rows,enabled,start,end) if weight_detail else {}
        return decorate_report({
            'days':days,'start':start,'end':end,**period_fields(p),'today':today,
            'module_cards':module_cards,'measurements':metrics,'enabled':enabled,**weight,
        })
    notes=context_notes(room,observed_rows,start,end) if 'observation' in enabled else []
    inventory=inventory_report(room,rows,p,cutoff) if 'inventory' in enabled else {'items':[],'issues':[]}
    weight=latest_weight_context(room,observed_rows,enabled,start,end)
    result={'days':days,'start':start,'end':end,**period_fields(p),
            'today':today,'module_cards':module_cards,'measurements':metrics,'notes':notes,
            'counts':counted_modules(room,compared,enabled,p),'inventory':inventory,
            'expenses':expense_report(room,periods.comparison_rows(rows,cutoff),p) if 'expense' in enabled else [],
            'training_rates':training_rates(compared,p,room) if 'training' in enabled else [],
            'relations':relationships(metrics,enabled,notes,inventory,weight),
            'periods':[{'days':n,'label':periods.period(n,end,today).current_name,'url':'?days='+str(n),'selected':n==days} for n,_ in periods.CHOICES],
            'enabled':enabled,'selected_module_count':len(enabled),'comparison_module_count':len(module_cards),
            'record_count':sum(start<=row_date(a,ZoneInfo(room.timezone))<=end for a in rows),
            'today_observations':[{'date':a.occurred_at,'text':str(a.payload.get('detail') or a.note or '직접 남긴 변화 관찰'),'url':reverse('record_detail',args=[room.pk,a.pk])} for a in reversed(observed_rows) if a.module in ('observation','toilet') and a.payload.get('condition')=='different' and row_date(a,ZoneInfo(room.timezone))==today][:5],
            'profile_url':reverse('room_settings',args=[room.pk]),'can_edit_profile':member.can_manage,**weight}
    if not module_index_only:
        if include_schedule:
            result['schedule'] = completion_summary(member, start, end, now=now)
        result['integrated'] = _integrate_visible_rows(member, result, rows, now, weight_benchmarks=result.get('weight_benchmarks'), screen=screen)
    from .display_values import decorate_report
    return decorate_report(result)
