"""Reusable record settings with explicit defaults and frozen per-event provenance."""
import uuid
from copy import deepcopy

from django import forms
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from care import services
from care.forms import MultilineTextarea, RecordForm
from care.models import RecordPreset
from care.modules import SELECTABLE_MODULES

PRESET_FIELDS = {'meal':('product','food_name','quantity','unit'), 'treat':('product','food_name','quantity','unit','reason'),
                'water':('kind','container','amount','unit'), 'drink':('amount','unit','container'),
                'play':('kind',),'training':('skill',),
                'hygiene':('product','task','used_quantity','used_unit'),'cleaning':('product','target','task','used_quantity','used_unit'),'medication':('product','used_quantity','used_unit'),
                'veterinary':('kind','clinic','detail'),'sleep':('kind',)}
PRESET_MODULES = set(PRESET_FIELDS)


def visible_presets(member):
    """Keep legacy product links inside the same room and product privacy policy."""
    from care.inventory.supplies import visible_products
    return RecordPreset.objects.filter(room=member.room, module__in=PRESET_MODULES.intersection(services.visible_modules(member))).filter(
        Q(product__isnull=True) | Q(product__in=visible_products(member)))


class PresetForm(forms.Form):
    request_token = forms.UUIDField(widget=forms.HiddenInput,required=False,initial=uuid.uuid4)
    title = forms.CharField(label='프리셋 이름',max_length=100,help_text='예: 아침 사료 60g, 닭고기 간식, 양치, 영양제')
    is_default = forms.BooleanField(label='이 항목의 기본 프리셋으로 사용',required=False)
    active = forms.BooleanField(label='이 프리셋 사용',required=False,initial=True)
    version = forms.IntegerField(widget=forms.HiddenInput,required=False)

    def __init__(self,*args,member,module,instance=None,**kwargs):
        self.member,self.module,self.instance=member,module,instance
        initial=kwargs.setdefault('initial',{})
        if instance:
            initial.update(instance.data,title=instance.title,is_default=instance.is_default,active=instance.active,version=instance.version)
            if instance.product_id:initial['product']=str(instance.product_id)
        super().__init__(*args,**kwargs)
        spec=RecordForm(room=member.room,module=module,member=member,simple=True)
        for key in PRESET_FIELDS[module]:
            self.fields[key]=deepcopy(spec.fields[key])
            self.fields[key].initial=initial.get(key,spec.initial.get(key))
            if key=='product' and module in ('meal','treat') and instance and instance.product_id:
                from care.models import Product
                self.fields[key].queryset=Product.objects.filter(room=member.room,category__in=(module,'both')).filter(Q(active=True)|Q(pk=instance.product_id))
        if module=='drink':
            if instance is None:
                self.fields['is_default'].initial=not RecordPreset.objects.filter(room=member.room,module=module,active=True,is_default=True).exists()
            self.fields['title'].help_text='예: 작은 컵 50mL'
            self.fields['amount'].help_text='한 번 누를 때 기록할 양이에요.'
        if module in ('meal','treat'):
            self.fields['quantity'].required=True
            self.fields['quantity'].help_text='기본으로 줄 양이에요.'
        self.fields['note']=forms.CharField(label='메모 (선택)',required=False,max_length=1000,widget=MultilineTextarea(attrs={'rows':3}),initial=initial.get('note',''))

    def clean(self):
        data=super().clean()
        if self.module in ('meal','treat') and not data.get('product') and not (data.get('food_name') or '').strip():
            self.add_error('food_name','등록한 제품을 고르거나 먹이 이름을 입력해 주세요.')
        if self.module=='sleep' and not data.get('kind'):
            data['kind']='rest'
        if self.module=='water' and data.get('kind')=='measured':
            self.add_error('kind','마신 물의 양은 음수량 항목에서 프리셋을 설정해 주세요.')
        if data.get('is_default') and not data.get('active'):
            self.add_error('is_default','사용 중인 프리셋만 기본으로 정할 수 있어요.')
        return data


@transaction.atomic
def save_preset(member,module,form,instance=None,*,_receipt=False):
    member=services.fresh_member(member);services.require_manager(member)
    if module not in PRESET_MODULES or module not in SELECTABLE_MODULES:
        raise ValidationError('이 항목에는 프리셋을 만들 수 없어요.')
    services.require_module(member,module)
    if not form.is_valid():raise ValidationError('프리셋 입력값을 확인해 주세요.')
    data=form.cleaned_data
    if instance is None and data.get('request_token') and not _receipt:
        from care.services.idempotency import once
        return once(member,form,'preset.create',lambda:save_preset(member,module,form,_receipt=True),module=module)
    if instance:
        preset=RecordPreset.objects.select_for_update().get(pk=instance.pk,room=member.room,module=module)
        if preset.version!=data.get('version'):raise services.Conflict('다른 사람이 프리셋을 바꿨어요. 최신 값을 확인해 주세요.')
        preset.version+=1
    else:preset=RecordPreset(room=member.room,module=module)
    product=data.get('product')
    if product:
        from care.inventory.supplies import USES, visible_products
        allowed = (module, 'both') if module in ('meal', 'treat') else USES.get(module, ())
        product = visible_products(member).filter(pk=product.pk, category__in=allowed).first()
        if product is None or (not product.active and product.pk != preset.product_id):
            raise ValidationError('사용 중인 이 공간의 제품을 다시 골라 주세요.')
    preset.title=data['title'];preset.product=product;preset.active=data['active'];preset.is_default=data['is_default']
    excluded={'title','product','is_default','active','version','request_token'}
    preset.data=services.json_safe({k:v for k,v in data.items() if k not in excluded})
    if module=='medication':preset.data.update(routine_title=preset.title,result='given')
    if module=='sleep':preset.data.update(routine_title=preset.title)
    if product:
        preset.data['product']=str(product.pk)
        if module in ('meal','treat'):preset.data['food_name']=product.name
    if preset.is_default:
        RecordPreset.objects.filter(room=member.room,module=module,is_default=True).exclude(pk=preset.pk).update(is_default=False, version=F('version')+1, updated_at=timezone.now())
    preset.full_clean();preset.save()
    from care.services.automation import sync_preset_automation
    sync_preset_automation(preset, member)
    services.bump(member.room,member,'preset.updated' if instance else 'preset.created',{'preset_id':str(preset.pk),'module':module})
    return preset


def snapshot(preset):
    return {'id':str(preset.pk),'version':preset.version,'title':preset.title,'data':preset_input(preset),
            'product_id':str(preset.product_id) if preset.product_id else None}


@transaction.atomic
def save_preset_entry(member, module, form, preset):
    member = services._lock_member(member)
    expected = form.cleaned_data["preset_version"]
    previous = member.room.activities.filter(client_key=form.cleaned_data["client_key"],
                                               module=module, author=member).first()
    original = previous.payload.get("_preset", {}) if previous else {}
    if original.get("id") == str(preset.pk) and (expected is None or original.get("version") == expected):
        form.server_metadata["_preset"] = original
    else:
        current = visible_presets(member).filter(pk=preset.pk, module=module, active=True).first()
        if current is None or current.version != expected:
            raise services.Conflict("프리셋이 바뀌었어요. 입력창을 다시 열어 내용을 확인해 주세요.")
        form.server_metadata["_preset"] = snapshot(current)
    return services._save_activity_locked(member, module, form)


def preset_input(preset):
    # Older saved settings must meet the current contract for a new observation.
    allowed = (*PRESET_FIELDS[preset.module], 'note')
    data = {key: deepcopy(preset.data[key]) for key in allowed if key != 'product' and key in preset.data}
    if preset.product_id:
        data['product'] = str(preset.product_id)
    if preset.module in ('medication', 'sleep'):
        data['routine_title'] = preset.title
    if preset.module == 'medication' and preset.data.get('result') == 'given':
        data['result'] = 'given'
    if preset.module == 'water' and data.get('kind') == 'measured':
        data.pop('amount', None)
    return data


def input_for(member,module,preset=None,*,at=None):
    """Server-specified defaults only. User measurement values are never guessed."""
    at=at or timezone.now()
    data={'client_key':str(uuid.uuid4()),'status':'done','occurred_at':at.astimezone().isoformat(),
          'performer':str(member.pk),'note':''}
    if preset:
        if not visible_presets(member).filter(pk=preset.pk, module=module).exists():
            raise PermissionDenied('이 프리셋의 물품을 사용할 권한이 없어요.')
        data.update(preset_input(preset))
    else:
        defaults={
          'water':{'kind':'replace','unit':'ml'},
          'walk':{'distance_unit':'km'},
          'toilet':{'kind':'observed','condition':'unknown'},
          'shedding':{'kind':'feather' if member.room.species=='bird' else 'molt' if member.room.species in ('reptile','amphibian') else 'fur'},
          'play':{'kind':'','reaction':'unknown'},'training':{'skill':''},
          'observation':{'category':'other','condition':'unknown'},
          'sleep':{'kind':'rest'},
        }
        data.update(defaults.get(module,{}))
    # Explicitly selected defaults do not mean all supplied food was consumed.
    data.pop('consumed',None)
    if module in ('meal','treat'):
        data.setdefault('unit','g')
    if module == 'play':
        data.setdefault('reaction', 'unknown')
    if module=='medication':
        data.update(result='given',routine_title=preset.title if preset else '')
    return data
