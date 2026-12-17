"""Purpose-specific views for phase7; all mutations reuse room-scoped services."""
import uuid
from datetime import date
from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import OperationalError
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from care import services
from care.forms import RecordForm, StatsFilterForm
from care.json_inputs import InvalidJSON, load_json
from care.models import Activity, Membership, RecordPreset
from care.modules import MODULES, RETIRED_MODULES, SELECTABLE_MODULES
from care.presentation import forms as ui_forms
from care.presentation.dashboard import board_data, today_context
from care.presentation.records import record_cards
from care.reporting import module_reports
from care.reporting.stats import get_statistics
from care.services import cadences, organization, record_actions, schedule
from care.services.records import replay_change_notice
from care.services.presets import PRESET_MODULES, PresetForm, preset_input, save_preset, save_preset_entry, visible_presets
from care.presentation.dashboard import schedule_context


@require_POST
def action(request,room_id):
    from care.services.completion import NeedsInput
    try:
        data=load_json(request.body)
    except (InvalidJSON,UnicodeDecodeError):
        get_object_or_404(services.my_memberships(request), room_id=room_id)
        return JsonResponse({'ok':False,'message':'요청 내용을 읽을 수 없어요. 입력을 확인해 주세요.'},status=400)
    try:
        if isinstance(data, dict) and data.get("check_saved") is True:
            # Receipt verification is read-only, even when a scheduled write is overdue.
            member = get_object_or_404(services.my_memberships(request), room_id=room_id)
            return JsonResponse({"ok": True, "saved": record_actions.saved_request(member, data)})
        room,member=services.get_room(request,room_id)
        result=record_actions.perform(member,data)
        return JsonResponse(result)
    except NeedsInput as exc:
        return JsonResponse({'ok':False,'requires_input':True,'message':' '.join(exc.messages),'fields':exc.fields,'form_url':exc.form_url},status=422)
    except services.Conflict as exc:
        return JsonResponse({'ok':False,'message':' '.join(exc.messages)},status=409)
    except ValidationError as exc:
        return JsonResponse({'ok':False,'message':' '.join(exc.messages)},status=422)
    except PermissionDenied:
        return JsonResponse({'ok':False,'message':'이 기록을 처리할 권한이 없어요.'},status=403)
    except OperationalError:
        return JsonResponse({'ok':False,'message':'지금은 저장할 수 없어요. 다시 시도해도 두 번 저장되지 않아요.'},status=503)


@require_GET
def navigation(request, room_id):
    services.get_room(request, room_id)
    from care.context import layout_template
    if layout_template(request) != "care/layout_mobile.html":
        return redirect("today", room_id=room_id)
    return render(request, "care/layout/navigation.html", {
        "title": "전체 메뉴", "active_tab": "navigation",
    })


@require_GET
def modules(request,room_id):
    room,member=services.get_room(request,room_id);cards,records=board_data(member,enabled_only=True)
    enabled=[x for x in cards if x['enabled']]
    sections=[{'key':key,'name':label,'rows':[x for x in enabled if x['category']==key]} for key,(label,_) in organization.MODULE_CATEGORIES.items()]
    allowed=set(services.visible_modules(member))
    history=[{'spec':MODULES[s.key]} for s in services.read_module_settings(room) if s.key in allowed and (not s.enabled or s.key in RETIRED_MODULES)]
    return render(request,'care/dashboard/modules.html',{'title':'기록 항목','active_tab':'modules','sections':sections,'enabled_modules':enabled,
        'inactive_modules':history,'today_date':services.local_date(room).isoformat(),'ongoing':record_cards((a for a in records if a.status=='active'), member),'live_page':True,**organization.browse_context(member),**schedule_context(member)})


@require_GET
def today(request, room_id):
    _, member = services.get_room(request, room_id)
    return render(request, "care/dashboard/today.html", today_context(member))


@require_GET
def overview(request,room_id):
    room,member=services.get_room(request,room_id)
    today_date = services.local_date(room)
    end = today_date
    if request.GET.get('end'):
        try:
            end = date.fromisoformat(request.GET['end'])
            if end.year < 1970 or end > today_date:
                raise ValueError()
        except (ValueError, TypeError):
            return render(request,'care/components/error.html',{'title':'기간을 확인해 주세요','detail':'종료일은 오늘까지의 날짜를 연-월-일 형식으로 입력해 주세요.'},status=400)
    json_output = request.GET.get('format') == 'json'
    report=module_reports.build_report(member,request.GET.get('days',7),end=end,integrated_only=json_output,include_schedule=False,screen=not json_output)
    if json_output:
        return JsonResponse({'integrated':report['integrated'],'period':{'start':report['start'],'end':report['end']},
                             'revision':report['integrated']['coverage']['room_revision']})
    from care.reporting import periods as calendar_periods
    from care.reporting.daily_grid import recent_days
    report['daily_grid'] = recent_days(member, report['end'])
    report['periods'] = [{'days': n, 'label': calendar_periods.period(n, report['end'], today_date).current_name,
                          'selected': n == report['days'],
                          'url': '?' + urlencode({'days': n, 'end': report['end'].isoformat()})}
                         for n, _ in calendar_periods.CHOICES]
    return render(request,'care/statistics/overview.html',{'title':'최근 통계','active_tab':'overview','report':report,
        'integrated':report.get('integrated',{}),'live_page':True})


@require_GET
def module_page(request,room_id,module):
    room,member=services.get_room(request,room_id);services.require_module(member,module)
    cards,records=board_data(member,module=module);canonical=schedule.logical_module(module)
    card=next((c for c in cards if c['spec'].key==canonical),None)
    report=module_reports.build_report(member,request.GET.get('days',7),end=services.local_date(room),module=canonical,card_only=True,screen=True)
    current=next((c for c in report['module_cards'] if c['key']==canonical),None)
    from django.core.paginator import Paginator
    query=Activity.objects.filter(room=room,module__in=[k for k in services.visible_modules(member) if schedule.logical_module(k)==canonical]).select_related('author','performer').order_by('-occurred_at','-created_at','-id')
    from care.inventory.supplies import visible_records
    query=visible_records(member,query)
    if request.GET.get('include_cancelled')!='1':query=query.filter(voided=False)
    page=Paginator(query,20).get_page(request.GET.get('page'))
    page.object_list=record_cards(page.object_list, member)
    matching=page.object_list
    return render(request,'care/dashboard/module.html',{'title':MODULES[module].name,'spec':MODULES[module],'active_tab':'modules',
        'card':card,'comparison':current,'report':report,'ongoing':record_cards((a for a in records if a.status=='active' and schedule.logical_module(a.module)==canonical), member),'records':matching,'page_obj':page,'include_cancelled':request.GET.get('include_cancelled')=='1','retired_module':module in RETIRED_MODULES,
        'canonical_name':MODULES[canonical].name,'canonical_url':reverse('module',args=[room.pk,canonical]),
        'auto_record_eligible':canonical in ('meal','treat','water','hygiene','cleaning'),'live_page':True})


@require_GET
def statistics(request,room_id,module):
    room,member=services.get_room(request,room_id);services.require_module(member,module)
    from care.reporting import periods as calendar_periods
    today_date = services.local_date(room)
    end = today_date
    choices=[calendar_periods.period(n,end,today_date) for n,_ in calendar_periods.CHOICES]
    initial={'start':choices[0].start,'end':end}
    submitted={'start':request.GET.get('start'),'end':request.GET.get('end')} if 'start' in request.GET or 'end' in request.GET else None
    form=StatsFilterForm(submitted,initial=initial);chosen=initial if submitted is None else form.cleaned_data if form.is_valid() else {}
    stats=get_statistics(room,module,chosen['start'],chosen['end'],member=member,screen=True) if chosen else None
    candidates = [calendar_periods.period(n, chosen['end'], today_date) for n, _ in calendar_periods.CHOICES] if chosen and chosen['end'] <= today_date else []
    matching = [p.mode for p in candidates if chosen['start'] == p.start and chosen['end'] == p.end]
    asked = {"7": 7, "30": 30, "90": 90}.get(request.GET.get('mode'))
    # Historical links retain their chosen calendar range and comparison mode.
    mode = asked if asked in matching else (matching[0] if matching else None)
    report=module_reports.build_report(member,mode,end=chosen.get('end'),module=module,card_only=True,screen=True) if mode else None
    card=next((c for c in report['module_cards'] if c['key']==schedule.logical_module(module)),None) if report else None
    custom_weight = None
    if chosen and module == 'weight' and report is None:
        custom_weight = module_reports.build_report(member, end=chosen['end'], module='weight',
                                                    weight_start=chosen['start'], card_only=True)
    periods=[{'label':p.current_name,'url':'?start='+p.start.isoformat()+'&end='+p.end.isoformat()+'&mode='+str(p.mode),
              'selected':bool(chosen and p.mode==mode and chosen['start']==p.start and chosen['end']==p.end)} for p in choices]
    return render(request,'care/statistics/statistics.html',{'title':MODULES[module].name+' 통계','active_tab':'overview','spec':MODULES[module],
        'stats':stats,'form':form,'periods':periods,'report':report,'comparison':card,'custom_weight':custom_weight})


@require_http_methods(['GET','POST'])
def entry(request,room_id,module):
    room,member=services.get_room(request,room_id)
    disabled = None
    try:
        services.require_module(member, module, adding=True)
    except ValidationError as exc:
        if request.method != "POST" or not request.POST or module in RETIRED_MODULES:
            return render(request,'care/components/error.html',{'title':'사용하지 않는 기능이에요','detail':' '.join(exc.messages)},status=409)
        disabled = " ".join(exc.messages)
    if module in RETIRED_MODULES:return redirect('record_entry',room_id=room.pk,module=RETIRED_MODULES[module])
    initial={'client_key':str(uuid.uuid4()),'occurred_at':timezone.localtime(),'status':'done'}
    preset=None
    reuse_note = ""
    source = None
    feeding = module in ("meal", "treat")
    reuse = request.GET.get("reuse")
    if request.method == "GET" and feeding and not request.GET.get("preset") and not request.GET.get("product"):
        if not reuse:
            default = visible_presets(member).filter(module=module, active=True, is_default=True).first()
            if default:
                return redirect(request.path + "?preset=" + str(default.pk))
            reuse = "latest"
    if request.method == "GET" and reuse and feeding and not request.GET.get("preset"):
        from care.inventory.supplies import require_record_access, visible_products
        from care.reporting.stats import is_automatic
        records = Activity.objects.filter(room=room, module=module, status="done", voided=False)
        if reuse == "latest":
            recent = records.filter(occurred_at__lte=timezone.now()).order_by("-occurred_at", "-created_at", "-pk")
            source = next((row for row in recent.iterator(chunk_size=10)
                           if row.payload.get("quantity") and not is_automatic(row)), None)
        else:
            try:
                source_id = uuid.UUID(reuse)
            except ValueError:
                raise Http404()
            source = get_object_or_404(records, pk=source_id)
    if source is not None:
        require_record_access(member, source)
        if is_automatic(source):
            raise Http404()
        initial.update({key: source.payload.get(key) for key in ("food_name", "quantity", "unit")})
        reuse_note = "지난 급여량을 불러왔어요. 필요하면 수정해 주세요."
        product_id = source.payload.get("product_id")
        if product_id:
            try:
                product_id = uuid.UUID(str(product_id))
            except (ValueError, TypeError):
                product_id = None
            if product_id and visible_products(member).filter(pk=product_id, active=True, category__in=(module, "both")).exists():
                initial["product"] = str(product_id)
            else:
                reuse_note = "지난번 제품은 현재 사용할 수 없어요. 이번에 준 먹이를 확인해 주세요."
    if request.GET.get('preset'):
        try:
            preset_id = uuid.UUID(request.GET['preset'])
        except ValueError:
            raise Http404()
        visible = visible_presets(member)
        if request.method == 'GET':
            visible = visible.filter(active=True)
        preset=get_object_or_404(visible,pk=preset_id,module=module)
        initial.update(preset_input(preset))
    if request.method=='GET' and request.GET.get('product'):
        from care.inventory.supplies import visible_products
        try:
            product_id = uuid.UUID(request.GET['product'])
        except ValueError:
            raise Http404()
        product=get_object_or_404(visible_products(member),pk=product_id,active=True)
        initial['product']=str(product.pk)
        if module=='medication':initial['routine_title']=product.name
    form=RecordForm(request.POST or None,room=room,module=module,member=member,simple=True,initial=initial)
    if preset:
        form.fields["preset_version"] = forms.IntegerField(required=False, min_value=1, initial=preset.version, widget=forms.HiddenInput)
    if module in record_actions.TIMERS:
        form.fields['status'].choices=[('done','완료'),('active','진행 중')]
    status=200
    if disabled:
        form.add_error(None, disabled + " 다시 켠 후에 이 입력창에서 저장해 주세요.")
        status = 409
    elif request.method=='POST' and form.is_valid():
        try:
            if preset:
                record,created=save_preset_entry(member,module,form,preset)
            else:
                record,created=services.save_activity(member,module,form)
            notice = None if created else replay_change_notice(record)
            message = notice or ('기록을 저장했어요.' if created else '이미 저장된 기록이에요.')
            if ui_forms.in_dialog(request):
                return ui_forms.saved(request,message,reverse('record_detail',args=[room.pk,record.pk]),id=str(record.pk),created=created)
            messages.add_message(request, messages.INFO if notice else messages.SUCCESS, message)
            return redirect('record_detail',room_id=room.pk,activity_id=record.pk)
        except ValidationError as exc:form.add_error(None,' '.join(exc.messages));status=409 if isinstance(exc,services.Conflict) else 422
        except OperationalError:form.add_error(None,'지금은 저장할 수 없어요. 다시 시도해 주세요.');status=503
    elif request.method == 'POST':
        status = 422
    return ui_forms.render_input(request,'care/records/entry.html',{'recent_feeding_url':request.path + '?reuse=latest' if feeding and preset else None,
        'reuse_note':reuse_note,'title':MODULES[module].name+' 기록','active_tab':'modules','spec':MODULES[module],
        'form':form,'preset':preset,'is_timer':module in record_actions.TIMERS,'back_url':reverse('modules',args=[room.pk])},status=status)


@require_GET
def presets(request,room_id,module):
    room,member=services.get_room(request,room_id);services.require_module(member,module)
    if module not in PRESET_MODULES:raise Http404()
    return render(request,'care/records/presets.html',{'title':MODULES[module].name+' 프리셋','spec':MODULES[module],'active_tab':'modules',
        'presets':visible_presets(member).filter(module=module).select_related('product')})


@require_http_methods(['GET','POST'])
def preset_edit(request,room_id,module,preset_id=None):
    room,member=services.get_room(request,room_id);services.require_manager(member);services.require_module(member,module)
    if module not in PRESET_MODULES:raise Http404()
    instance=get_object_or_404(RecordPreset,pk=preset_id,room=room,module=module) if preset_id else None
    form=PresetForm(request.POST or None,member=member,module=module,instance=instance)
    form.fields['request_token'].required=instance is None
    status=200
    if request.method=='POST' and form.is_valid():
        try:
            preset=save_preset(member,module,form,instance)
            if ui_forms.in_dialog(request):
                return ui_forms.saved(request,'프리셋을 저장했어요.',reverse('record_presets',args=[room.pk,module]),id=str(preset.pk))
            messages.success(request,'프리셋을 저장했어요.')
            return redirect('record_presets',room_id=room.pk,module=module)
        except ValidationError as exc:form.add_error(None,' '.join(exc.messages));status=409 if isinstance(exc,services.Conflict) else 422
    return ui_forms.render_input(request,'care/records/entry.html',{'title':MODULES[module].name+' 프리셋 '+('수정' if instance else '추가'),'form':form,
        'spec':MODULES[module],'active_tab':'modules','back_url':reverse('record_presets',args=[room.pk,module]),'submit_label':'프리셋 저장'},status=status)


@require_GET
def routines(request,room_id):
    room,member=services.get_room(request,room_id);day=services.local_date(room)
    entries=schedule.opportunities(member,day,day)
    relative=cadences.schedule(member,include_paused=True)
    for row in relative:row['timing']=schedule.relative_date(row['next_due'],day)
    from care.services.routines import definitions, suggested_activity
    rows = definitions(member)
    suggestion = None
    if member.can_manage and not rows:
        enabled = {item.key for item in services.read_module_settings(room) if item.enabled}
        key = suggested_activity(room, enabled)
        suggestion = MODULES[key] if key else None
    return render(request,'care/routines/schedules.html',{'title':'루틴·반복 알림','active_tab':'routines','schedule_entries':entries,
        'definitions':rows,'suggestion':suggestion,'cadences':relative,'day':day,
        'schedule_changes_at':schedule.next_schedule_change(room, day, entries)})


@require_POST
def dismiss_notice(request,room_id):
    room,member=services.get_room(request,room_id)
    try:
        data=load_json(request.body);changed=schedule.dismiss(member,str(data.get('key','')),str(data.get('stage','')))
        return JsonResponse({'ok':True,'changed':changed,'message':'안내를 닫았어요. 일정은 그대로 있어요.'})
    except (InvalidJSON,AttributeError):return JsonResponse({'ok':False,'message':'안내 요청을 확인해 주세요.'},status=400)
    except ValidationError as exc:return JsonResponse({'ok':False,'message':' '.join(exc.messages)},status=409)
    except OperationalError:return JsonResponse({'ok':False,'message':'지금은 안내를 닫을 수 없어요. 잠시 후 다시 시도해 주세요.'},status=503)


@require_http_methods(['GET','POST'])
def member_panel(request,room_id,member_id):
    room,actor=services.get_room(request,room_id);target=get_object_or_404(Membership,pk=member_id,room=room,active=True)
    status=200;problem='';success=''
    if request.method=='POST':
        action_=request.POST.get('action','')
        try:
            if action_=='profile':
                if target.pk!=actor.pk:raise PermissionDenied()
                name=request.POST.get('name','').strip()
                from care.services.memberships import update_personal
                update_personal(actor, name, request.POST.get('notices') == 'on')
                target.refresh_from_db();success='내 설정을 저장했어요.'
            elif action_ in ('promote','demote','remove','role'):
                if action_=='role':
                    services.require_owner(actor)
                    role=request.POST.get('role')
                    if role not in ('admin','guest'):raise ValidationError('변경할 역할을 선택해 주세요.')
                    action_='promote' if role=='admin' else 'demote'
                services.change_member(actor,target.pk,action_,revoke_links=request.POST.get('revoke_links')=='1')
                success='설정을 저장했어요.';target.refresh_from_db()
            elif action_=='leave':
                if target.pk!=actor.pk:raise PermissionDenied()
                services.leave_room(actor)
                return redirect('home')
            else:raise ValidationError('지원하지 않는 구성원 설정이에요.')
        except ValidationError as exc:problem=' '.join(exc.messages);status=422
    roles={'owner':'항목·일정 설정, 기록 관리, 초대와 구성원 권한을 관리해요.',
           'admin':'항목·일정과 허용된 기록을 관리해요. 권한 변경과 내보내기는 방장만 할 수 있어요.',
           'guest':'일상을 기록하고 내 기록을 고칠 수 있어요. 투약·병원·지출은 공간 설정에 따라 가려질 수 있어요.'}
    template='care/space/_member_panel.html' if request.headers.get('X-Taily-Panel')=='1' else 'care/space/member.html'
    return render(request,template,{'title':target.display_name+' · 구성원','active_tab':'members','target_member':target,
        'is_self':target.pk==actor.pk,'role_description':roles[target.role],'problem':problem,'success':success,
        'profile_name':request.POST.get('name',target.display_name) if problem else target.display_name,
        'profile_notices':request.POST.get('notices')=='on' if problem and request.POST.get('action')=='profile' else target.notices_enabled,
        'record_url':reverse('records',args=[room.pk])+'?author='+str(target.pk)},status=status)


@require_GET
def evidence(request,room_id):
    from datetime import date
    room,member=services.get_room(request,room_id)
    try:
        until=date.fromisoformat(request.GET['end']) if request.GET.get('end') else services.local_date(room)
        if until and (until.year<1970 or until>services.local_date(room)):
            raise ValueError()
    except ValueError:
        return render(request,'care/components/error.html',{'title':'날짜 확인','detail':'올바른 비교 기준일을 선택해 주세요.'},status=400)
    metric_key = request.GET.get('metric', '')
    module = metric_key.partition('_')[0]
    if module not in SELECTABLE_MODULES:
        raise Http404('볼 수 없는 비교 항목이에요.')
    report=module_reports.build_report(member,request.GET.get('days',7),end=until,module=module,card_only=True)
    selected=next((m for m in report['measurements'] if m['key']==metric_key),None)
    if selected is None:raise Http404('볼 수 없는 비교 항목이에요.')
    side=request.GET.get('period','all')
    if side not in ('all','before','recent'):raise Http404()
    ids=list(dict.fromkeys(i for k in ('before','recent') if side=='all' or side==k for i in selected[k]['ids']))
    rows=Activity.objects.filter(room=room,pk__in=ids,module__in=services.visible_modules(member),voided=False).select_related('author','performer').order_by('-occurred_at')
    return render(request,'care/statistics/evidence.html',{'title':selected['name']+' · 비교 근거','active_tab':'overview','metric':selected,'report':report,
        'side':side,'records':record_cards(rows, member),'evidence_count':len(ids)})
