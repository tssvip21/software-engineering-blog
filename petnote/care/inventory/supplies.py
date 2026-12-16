"""One catalogue and one stock ledger for food and explicit care-supply use."""
import json
from collections import defaultdict
from decimal import Decimal
from itertools import islice
from functools import cached_property
from urllib.parse import urlencode

from django import forms
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Case, Q, TextField, When
from django.db.models.fields.json import KeyTextTransform
from django.urls import reverse
from django.utils import timezone

from care import services
from care.forms import MultilineTextarea, ProductForm
from care.inventory import ledger as inventory_ledger
from care.models import Activity, Product, RecordPreset
from care.record_fields import JSONTextValue
from care.services.profiles import apply_once

FOOD=('meal','treat','both')
PRIVATE=('supp','medicine')
CATEGORIES=(('meal','사료'),('treat','간식'),('both','사료·간식 공용'),('supp','영양제'),('medicine','약·구충제'),('hygiene','위생용품'),('supply','생활 소모품'))
USES={'medication':('supp','medicine'),'hygiene':('hygiene',),'cleaning':('hygiene','supply')}
RECORD_MODULE = {'meal':'meal', 'treat':'treat', 'both':'meal', 'supp':'medication', 'medicine':'medication',
                 'hygiene':'hygiene', 'supply':'cleaning'}
USE_MODULES=tuple(USES)
STOCK_MODULES=('inventory','meal','treat',*USE_MODULES)
USE_UNITS=(('g','g'),('mg','mg'),('kg','kg'),('ml','ml'),('l','L'),('piece','개'))


def can_see_private(member):return 'medication' in services.visible_modules(member)


def visible_products(member):
    q=Product.objects.filter(room=member.room)
    if not member.active:
        return q.none()
    return q if can_see_private(member) else q.exclude(category__in=PRIVATE)


def _stock_name(payload):
    item = payload.get('item') if isinstance(payload, dict) else None
    return inventory_ledger.normalized_item(item) if isinstance(item, str) else ''


def hidden_stock_names(member):
    if can_see_private(member):return set()
    names=set(Product.objects.filter(room=member.room,category__in=PRIVATE).exclude(stock_item='').values_list('stock_item',flat=True))
    # Past private use remains private after renaming/disconnecting a current item.
    candidates = (Q(module='medication', payload__has_key='_stock')
                  | (Q(module='inventory') & (Q(payload__has_key='_supply_private') | Q(payload__has_key='_supply'))))
    for row in Activity.objects.filter(candidates, room=member.room).values('module', 'payload'):
        p=row['payload']
        if not isinstance(p, dict):
            continue
        stock, supply = p.get('_stock'), p.get('_supply')
        if row['module']=='medication' and isinstance(stock,dict) and _stock_name(stock):names.add(_stock_name(stock))
        if row['module']=='inventory' and (p.get('_supply_private') or isinstance(supply,dict) and supply.get('category') in PRIVATE):
            if _stock_name(p):names.add(_stock_name(p))
    return {inventory_ledger.normalized_item(name) for name in names}


def record_visible(member, record, *, hidden_names=None):
    if not member.active or record.room_id != member.room_id:
        return False
    if record.module not in services.visible_modules(member):
        return False
    if record.module != "inventory" or can_see_private(member):
        return True
    if hidden_names is None:
        hidden_names = hidden_stock_names(member)
    name = _stock_name(record.payload)
    return bool(name) and name not in hidden_names


def revision_visible(member, activity, revision, *, hidden_names):
    """A public current record can contain formerly private inventory snapshots."""
    if activity.module != 'inventory' or can_see_private(member):
        return True
    for snapshot in (revision.before, revision.after):
        if not snapshot:
            continue
        payload = snapshot.get('payload') if isinstance(snapshot, dict) else None
        name = _stock_name(payload)
        if not name:
            return False
        supply = payload.get('_supply')
        if (payload.get('_supply_private') or isinstance(supply, dict) and supply.get('category') in PRIVATE
                or name in hidden_names):
            return False
    return True


def visible_records(member, query, *, hidden_names=None):
    if not member.active:
        return query.none()
    query = query.filter(room_id=member.room_id, module__in=services.visible_modules(member))
    if can_see_private(member):
        return query
    # An unclassifiable historic stock name must not be treated as public.
    label = JSONTextValue('payload', 'item')
    query = query.alias(_stock_label=label).filter(~Q(module='inventory') | Q(_stock_label__regex=r'\S'))
    names = hidden_stock_names(member) if hidden_names is None else hidden_names
    if not names:
        return query
    # Classify distinct stored spellings once, without loading one payload or
    # building one exclusion parameter per activity. Python's Unicode casefold
    # and whitespace rules match ledger identity on both supported databases.
    spellings = (query.filter(module='inventory').order_by().annotate(stock_label=label)
                 .values_list('stock_label', flat=True).distinct())
    private = [value for value in spellings if inventory_ledger.normalized_item(value) in names]
    return query.exclude(module='inventory', _stock_label__in=private) if private else query


def filter_rows(member, rows, *, hidden_names=None):
    allowed = set(services.visible_modules(member))
    hidden = hidden_names
    restricted = not can_see_private(member)
    visible = []
    from care.services.record_visibility import prepare_routine_versions, shared_record
    for row in rows:
        if row.room_id != member.room_id or row.module not in allowed:
            continue
        if restricted and row.module == "inventory":
            if hidden is None:
                hidden = hidden_stock_names(member)
            name = _stock_name(row.payload)
            if not name or name in hidden:
                continue
        visible.append(row)
    versions = prepare_routine_versions(member, ((row.module, row.payload) for row in visible if isinstance(row, Activity)
                                                 and row.module in ('sleep', 'medication')))
    return [shared_record(member, row, versions=versions) for row in visible]


def require_record_access(member, record, *, hidden_names=None):
    if not record_visible(member, record, hidden_names=hidden_names):
        raise PermissionDenied('이 물품 기록을 볼 수 있는 권한이 없어요.')


def catalogue_errors(member, previous, data):
    """The form and the locked save use the same stock/history constraints."""
    category = data.get('category')
    if category not in dict(CATEGORIES):
        return {}
    errors = {}
    if previous:
        if previous.category != category:
            linked_modules = RecordPreset.objects.filter(
                room=member.room, product=previous).values_list('module', flat=True)
            if any(category not in ((module, 'both') if module in ('meal', 'treat') else USES.get(module, ()))
                   for module in linked_modules):
                errors['category'] = '연결된 프리셋에서 사용할 수 없는 종류예요. 프리셋의 물품 연결을 먼저 바꿔 주세요.'
        def family(value):
            return 'food' if value in FOOD else 'private' if value in PRIVATE else value
        if (family(previous.category) != family(category)
                and Activity.objects.filter(room=member.room, payload__product_id=str(previous.pk)).exists()):
            errors['category'] = '사용 이력이 있는 물품은 다른 종류로 바꿀 수 없어요. 새 물품으로 등록해 주세요.'
        if (previous.stock_item and data.get('stock_item')
                and previous.stock_unit != data.get('stock_unit')):
            name = inventory_ledger.normalized_item(previous.stock_item)
            payloads = Activity.objects.filter(room=member.room, module='inventory',
                                               status='done', voided=False).values_list('payload', flat=True)
            if any(_stock_name(payload) == name for payload in payloads):
                errors['stock_unit'] = '기존 재고 기록의 단위는 유지해요. 다른 기준은 새 물품과 재고로 등록해 주세요.'
    if data.get('stock_item'):
        name = inventory_ledger.normalized_item(data['stock_item'])
        others = Product.objects.filter(room=member.room).exclude(stock_item='')
        if previous:
            others = others.exclude(pk=previous.pk)
        for other in others.only('stock_item', 'stock_unit', 'category'):
            if (inventory_ledger.normalized_item(other.stock_item) == name
                    and (category in PRIVATE) != (other.category in PRIVATE)):
                errors['stock_item'] = '민감한 물품과 일반 물품의 재고는 별도 이름으로 관리해 주세요.'
                break
    return errors


def stock_names(member, search=""):
    """Distinct inventory names for the picker, keeping digit-like text as entered."""
    query = Activity.objects.filter(room=member.room, module="inventory", voided=False)
    query = visible_records(member, query).annotate(inventory_name=JSONTextValue("payload", "item"))
    query = query.filter(inventory_name__regex=r"\S")
    if search:
        query = query.filter(inventory_name__icontains=search)
    return query.values_list("inventory_name", flat=True).order_by("inventory_name").distinct()


class SupplyForm(ProductForm):
    track_stock=forms.BooleanField(label='이 물품의 재고 관리',required=False,help_text='기록한 사용량과 자동 기록 양만큼 재고에서 빼요.')
    class Meta(ProductForm.Meta):
        fields=['name','brand','category','notes','package_label','package_amount','package_unit',*ProductForm.Meta.fields[3:]]
        labels={**ProductForm.Meta.labels,'name':'물품 이름','category':'물품 종류','notes':'물품 메모 (선택)','active':'기록에서 선택할 수 있게 하기'}
        widgets={**ProductForm.Meta.widgets,'notes':MultilineTextarea(attrs={'rows':2})}

    def __init__(self,*args,member,**kwargs):
        self.member=member
        super().__init__(*args,**kwargs)
        self.is_supply_form=True
        self.fields['category'].choices=CATEGORIES
        self.fields['request_token'].required=True
        for field in ('energy_basis','protein_kind','fat_kind'):self.fields[field].required=False
        self.fields['track_stock'].initial=bool(self.instance.stock_item)
        self.fields['stock_item'].label='재고 이름 (선택)'
        self.fields['stock_item'].help_text='비우면 물품 이름을 사용해요. 이미 있는 재고를 연결할 때는 같은 이름과 단위를 선택하세요.'
        self.fields['stock_item'].widget.attrs.update({'list':'stock-name-options','placeholder':'물품 이름과 동일'})
        self.fields['stock_unit'].label='재고 기준 단위'
        self.fields['stock_unit'].help_text='무게는 g, 부피는 ml, 개수는 개로 관리해요. 입력할 때 kg·L도 사용할 수 있어요.'
        self.fields['package_label'].label='개수 이름 (선택)'
        self.fields['package_label'].help_text='통·봉지·장처럼 실제로 세는 이름을 골라요.'
        self.fields['package_amount'].label='하나에 든 양 (선택)'
        self.fields['package_amount'].help_text='포장에 적힌 전체 용량이에요. 간식 한 조각의 무게와 구분해요.'
        self.fields['package_amount'].widget.attrs.update(min='0.001',step='0.001')
        self.fields['package_unit'].label='포장 용량 단위'
        self.fields['stock_unit'].label='남은 재고를 관리할 기준'
        self.fields['stock_unit'].choices=[('','선택'),('g','내용물 무게 (g)'),('ml','내용물 부피 (ml)'),('piece','물품 개수')]
        self.fields['stock_unit'].help_text='조금씩 덜어 쓰면 무게·부피, 통째로 쓰면 개수로 관리해요. 입고할 때는 등록한 포장 개수로도 적을 수 있어요.'
        self.fields['source'].required=False
        self.order_fields(['name','brand','category','notes','package_label','package_amount','package_unit','track_stock','stock_item','stock_unit','energy','energy_basis','grams_per_piece','protein','protein_kind','fat','fat_kind','source','active','version','request_token'])

    @cached_property
    def stock_names(self):
        return list(stock_names(self.member))

    def clean(self):
        # Avoid demanding nutrition facts for non-food items, including forged hidden values.
        data=forms.ModelForm.clean(self)
        category=data.get('category')
        if category not in dict(CATEGORIES):return data
        if category in PRIVATE and not can_see_private(self.member):raise PermissionDenied()
        if category not in FOOD:
            for key in ('energy','protein','fat','grams_per_piece'):data[key]=None
            data.update(energy_basis='100g',protein_kind='min',fat_kind='min')
        else:
            data['energy_basis']=data.get('energy_basis') or '100g'
            data['protein_kind']=data.get('protein_kind') or 'min'
            data['fat_kind']=data.get('fat_kind') or 'min'
            for key in ('energy','protein','fat','grams_per_piece'):
                n=data.get(key)
                if n is not None and (n<0 or (key=='grams_per_piece' and n<=0)):
                    self.add_error(key,'올바른 양수를 입력해 주세요.' if key=='grams_per_piece' else '0 이상으로 입력해 주세요.')
            for key in ('protein','fat'):
                if data.get(key) is not None and data[key]>100:self.add_error(key,'100g당 성분량은 100g을 넘을 수 없어요.')
            if any(data.get(k) is not None for k in ('energy','protein','fat')) and not str(data.get('source','')).strip():
                self.add_error('source','영양정보를 확인한 출처를 적어 주세요.')
        amount=data.get('package_amount');unit=data.get('package_unit');label=data.get('package_label')
        if amount is not None and amount<=0:self.add_error('package_amount','포장 용량은 0보다 크게 입력해 주세요.')
        if bool(amount is not None)!=bool(unit):self.add_error('package_amount','포장 용량과 단위를 함께 입력해 주세요.')
        if amount is not None and not label:self.add_error('package_label','포장을 세는 이름도 골라 주세요.')
        if unit=='piece' and amount is not None and amount%1:self.add_error('package_amount','포장 안의 개수는 정수로 적어 주세요.')
        if category in FOOD and data.get('stock_unit')=='piece' and label not in ('',None,'개') and unit in ('g','kg','ml','l'):
            self.add_error('stock_unit','사료·간식 포장은 내용물 무게·부피로 관리해 주세요. 급여할 한 조각과 포장 한 개를 구분해요.')
        if data.get('track_stock') and amount is not None:
            allowed={'g':('g','kg'),'ml':('ml','l'),'piece':('g','kg','ml','l','piece')}.get(data.get('stock_unit'),())
            if unit not in allowed:self.add_error('package_unit','남은 재고와 같은 종류의 용량을 선택해 주세요.')
        if data.get('track_stock'):
            data['stock_item']=' '.join((data.get('stock_item') or data.get('name','')).split())
            if not data.get('stock_unit'):self.add_error('stock_unit','재고의 기준 단위를 선택해 주세요.')
        else:data['stock_item']='';data['stock_unit']=''
        previous = None if self.instance._state.adding else Product.objects.filter(
            pk=self.instance.pk, room=self.member.room).first()
        for field, message in catalogue_errors(self.member, previous, data).items():
            self.add_error(field, message)
        return data


def save_supply(member,form,instance=None):
    services.require_manager(member)
    if instance and not visible_products(member).filter(pk=instance.pk).exists():raise PermissionDenied()
    def save(actor):
        services.require_manager(actor)
        item=services.save_product(actor,form,instance.pk if instance else None,_receipt=True)
        return {'id':str(item.pk),'version':item.version,'changed':True}
    return apply_once(member,form,'supply.save',save,resource=str(instance.pk) if instance else 'new',manager_only=True)


def historical_package(payload):
    """Recover a structured package receipt without passing through stored internal fields."""
    pack = payload.get('_package') if isinstance(payload, dict) else None
    if not isinstance(pack, dict) or not _uuid(pack.get('product_id')) or type(pack.get('version')) is not int:
        return None
    if not isinstance(pack.get('label'), str) or pack.get('stock_unit') not in ('g', 'ml', 'piece'):
        return None
    if pack.get('unit') not in ('g', 'kg', 'ml', 'l', 'piece', ''):
        return None
    for key in ('count', 'amount', 'minimum_count'):
        if (key == 'count' or pack.get(key) is not None) and inventory_ledger.number(pack.get(key)) is None:
            return None
    keys = ('product_id', 'version', 'label', 'amount', 'unit', 'stock_unit', 'count', 'minimum_count')
    return {key: pack[key] for key in keys if key in pack}


def install_record_fields(form):
    """Attach optional product use to existing record forms; never infer a dose."""
    key=form.spec.key
    if key not in USES and key!='inventory':return
    original=form.instance.payload.get('product_id') if form.instance else None
    q=visible_products(form.member)
    if key in USES:q=q.filter(category__in=USES[key])
    if key=='inventory':q=q.filter(~Q(stock_item='') | Q(pk=original))
    q=q.filter(Q(active=True)|Q(pk=original))
    form.fields['product']=forms.ModelChoiceField(label='등록한 물품 (선택)',queryset=q.order_by('name'),required=False,empty_label='직접 입력',help_text='같은 물품 정보를 다시 입력하지 않아도 돼요.')
    # The selector and its client metadata describe the same request-time list.
    # Keep the queryset for live field validation, but do not read it again just
    # to render choices or find the selected product.
    from care.inventory import packaging
    if original and 'product' not in form.initial:form.initial['product']=original
    selected=form.data.get('product') if form.is_bound else form.initial.get('product')
    if form.catalogue_picker:
        catalogue = list(q.order_by('name', 'pk'))
        field = form.fields['product']
        field.choices = [('', field.empty_label), *[(str(p.pk), field.label_from_instance(p)) for p in catalogue]]
        field.widget.attrs['data-supply-module']=key
        field.widget.attrs['data-supply-options']=json.dumps([{'id':str(p.pk),'name':p.name,'stock_item':p.stock_item,'stock_unit':p.stock_unit,'package':packaging.info(p)} for p in catalogue],ensure_ascii=False)
        product=next((p for p in catalogue if str(p.pk) == str(selected)), None)
    else:
        # JSON clients page choices separately. Only a selected item can supply
        # form defaults or a package conversion for this request.
        product=q.filter(pk=selected).first() if _uuid(selected) else None
    form.original_stock_event = None
    if key == 'inventory' and product and form.instance and original == str(product.pk):
        form.original_stock_event, _ = inventory_ledger.movement(form.instance)
    if product and form.is_bound:
        data=form.data.copy()
        if key=='inventory' and not data.get('item'):
            data['item'] = form.original_stock_event['name'] if form.original_stock_event else product.stock_item
        if key=='medication' and not data.get('routine_title'):data['routine_title']=product.name
        form.data=data
    if product and not form.is_bound:
        if key=='inventory' and not form.instance:form.initial.update(item=product.stock_item,unit=product.stock_unit)
        elif key=='medication':form.initial.setdefault('routine_title',product.name)
    if key=='inventory':
        form.fields['unit'].choices=list(form.fields['unit'].choices)+[('package','포장 개수 (등록한 용량 기준)')]
        form.fields['package_version']=forms.IntegerField(required=False,widget=forms.HiddenInput)
        pack=packaging.info(product)
        previous=form.instance
        if previous is None and form.is_bound and _uuid(form.data.get('client_key')):
            previous=Activity.objects.filter(room=form.room,author=form.member,module='inventory',client_key=form.data['client_key']).first()
        oldpack = historical_package(previous.payload) if previous else None
        if oldpack and product and oldpack['product_id']==str(product.pk):
            pack=oldpack
            if not form.is_bound:
                form.initial.update(quantity=oldpack['count'],unit='package',minimum=oldpack.get('minimum_count'))
        if oldpack and pack is oldpack:
            form.package_previous_payload=previous.payload
            if form.catalogue_picker:
                choices=json.loads(form.fields['product'].widget.attrs['data-supply-options'])
                for choice in choices:
                    if choice['id']==pack['product_id']:choice['package']=pack
                form.fields['product'].widget.attrs['data-supply-options']=json.dumps(choices,ensure_ascii=False)
        form.initial['package_version']=pack['version'] if pack else None
        form.fields['quantity'].help_text='포장 개수로 적으면 등록한 용량으로 바꿔 재고에 반영해요. 뜯은 포장의 남은 양은 무게·부피로 적어 주세요.'
        form.fields['minimum'].help_text='위에서 고른 단위 기준이에요. 포장 개수라면 포장 수 기준으로 환산해요.'
        form.package_snapshot=pack
    if key in USES:
        form.fields['used_quantity']=forms.DecimalField(label='실제 사용량 (선택)',max_digits=12,decimal_places=3,min_value=Decimal('0.001'),required=False,help_text='재고에서 실제로 꺼내 쓴 양이에요.')
        form.fields['used_unit']=forms.ChoiceField(label='사용량 단위',choices=USE_UNITS,required=False)
        form.initial.setdefault('used_unit',product.stock_unit if product and product.stock_unit else 'piece')
        if product and product.stock_unit=='piece' and product.package_label and product.package_unit!='piece':
            form.fields['used_unit'].choices=[(k,product.package_label if k=='piece' else label) for k,label in USE_UNITS]
        if form.instance and form.instance.payload.get('_stock'):
            form.fields['refresh_stock']=forms.BooleanField(label='현재 물품의 재고 연결로 변경',required=False)
    # Put the product selector near the beginning, followed by the actual care fields.
    order=list(form.fields);order.remove('product');pos=order.index('status')+1
    order.insert(pos,'product');form.order_fields(order)


def _uuid(raw):
    import uuid
    try:uuid.UUID(str(raw));return True
    except (ValueError,TypeError,AttributeError):return False


def clean_record(form,data):
    key=form.spec.key;product=data.get('product')
    if key not in USES and key!='inventory':return data
    if product:
        if product.room_id!=form.room.pk:raise ValidationError('이 공간에 등록한 물품을 선택해 주세요.')
        if key=='inventory':
            original = form.original_stock_event
            stock_name = original['name'] if original else product.stock_item
            stock_unit = original['unit'] if original else product.stock_unit
            if not stock_name:form.add_error('product','먼저 물품의 재고 관리를 켜 주세요.')
            else:
                data['item'] = stock_name
                if data.get('unit')=='package':
                    from care.inventory.packaging import base_amount
                    pack=form.package_snapshot
                    factor=base_amount(pack)
                    if not factor:
                        form.add_error('unit','물품 수정에서 포장 이름과 용량을 먼저 등록해 주세요.')
                    elif data.get('package_version')!=pack['version']:
                        form.add_error('unit','포장 정보가 바뀌었어요. 물품을 다시 선택해 용량을 확인해 주세요.')
                    elif data.get('quantity') is not None:
                        for field in ('quantity','minimum'):
                            if data.get(field) is not None and data[field]%1:form.add_error(field,'포장 개수는 정수로 입력해 주세요. 남은 내용물은 무게·부피로 적어 주세요.')
                        if data.get('quantity') is not None:
                            if getattr(form,'package_previous_payload',None):data['item']=form.package_previous_payload['item']
                            form.package_receipt={**pack,'count':str(data['quantity']),'minimum_count':str(data['minimum']) if data.get('minimum') is not None else None}
                            data['quantity']*=factor
                            if data.get('minimum') is not None:data['minimum']*=factor
                            data['unit']=pack['stock_unit']
                allowed={'g':('g','kg','oz'),'ml':('ml','l'),'piece':('piece',)}.get(stock_unit,())
                if data.get('unit') not in allowed:form.add_error('unit','연결된 재고와 같은 종류의 단위를 선택해 주세요.')
    if key=='inventory':
        if data.get('unit')=='package' and not product:form.add_error('product','포장 용량을 등록한 물품을 선택해 주세요.')
        names = hidden_stock_names(form.member)
        if inventory_ledger.normalized_item(data.get('item')) in names:raise PermissionDenied()
    if key in USES:
        amount=data.get('used_quantity')
        if amount is not None and not product:form.add_error('product','사용량을 연결할 물품을 선택해 주세요.')
        if amount is not None and not data.get('used_unit'):form.add_error('used_unit','사용량 단위를 선택해 주세요.')
        if key=='medication' and data.get('result')=='skipped' and amount is not None:form.add_error('used_quantity','하지 않은 기록에는 사용량을 넣을 수 없어요.')
    return data


def record_payload(form,payload):
    key=form.spec.key
    if key not in USES and key!='inventory':return payload
    data=form.cleaned_data;product=data.get('product')
    payload['product_id']=str(product.pk) if product else None
    if key=='inventory':
        if getattr(form,'package_receipt',None):payload['_package']=form.package_receipt
        private_names={inventory_ledger.normalized_item(x) for x in Product.objects.filter(room=form.room,category__in=PRIVATE).exclude(stock_item='').values_list('stock_item',flat=True)}
        private=inventory_ledger.normalized_item(data.get('item')) in private_names
        if private or (form.instance and form.instance.payload.get('_supply_private')):payload['_supply_private']=True
        if product:payload['_supply']={'id':str(product.pk),'name':product.name,'brand':product.brand,'category':product.category,'version':product.version}
        previous = form.instance.payload if form.original_stock_event else getattr(form, 'package_previous_payload', None)
        if previous and isinstance(previous.get('_supply'), dict):
            payload['_supply'] = previous['_supply']
    if key in USES:
        amount=data.get('used_quantity');payload['used_quantity']=str(amount) if amount is not None else None
        payload['used_unit']=data.get('used_unit') or None
    return payload


def apply_usage(member,module,data,payload,activity):
    """Resolve a use snapshot once; changed products do not rewrite historical bindings."""
    if module not in USES:return payload
    product=data.get('product')
    same=bool(activity and activity.payload.get('product_id')==payload.get('product_id'))
    if product:
        product=Product.objects.get(room=member.room,pk=product.pk)
        if product.category not in USES[module] or (not product.active and not same):raise ValidationError('사용할 수 있는 물품을 다시 선택해 주세요.')
        if product.category in PRIVATE and not can_see_private(member):raise PermissionDenied()
        snapshot=activity.payload.get('_supply') if same else None
        payload['_supply']=snapshot or {'id':str(product.pk),'name':product.name,'brand':product.brand,'category':product.category,'version':product.version}
    else:payload.pop('_supply',None)
    binding=activity.payload.get('_stock') if same and not data.get('refresh_stock') else inventory_ledger.product_binding(product)
    if module=='medication' and data.get('result')=='skipped':binding=None
    amount=payload.get('used_quantity');unit=payload.get('used_unit')
    if unit=='mg' and amount is not None:amount=str(Decimal(amount)/1000);unit='g'
    effect=inventory_ledger.food_effect({'quantity':amount,'unit':unit},binding)
    if effect:
        effect['basis']='used';payload['_stock']=effect
    else:payload.pop('_stock',None)
    return payload


def _visible_stock_ledger(member, rows=None):
    if not member.active:
        return {"items": [], "issues": [], "events": []}
    rows = list(inventory_ledger.event_rows(member.room) if rows is None else rows)
    result = inventory_ledger.ledger(rows)
    hidden = hidden_stock_names(member)
    if not hidden and set(STOCK_MODULES).issubset(services.visible_modules(member)):
        return result
    visible_ids = {str(row.pk) for row in filter_rows(member, rows, hidden_names=hidden)}
    result['items'] = [item for item in result['items'] if item['key'][0] not in hidden]
    result['issues'] = [issue for issue in result['issues'] if issue['id'] in visible_ids]
    result['events'] = [event for event in result['events']
                        if event['id'] in visible_ids and event['key'][0] not in hidden]
    return result


def current_stock_ledger(member, *, threshold_only=False):
    """Reuse the same authorized current balance within a GET, including its visibility filter."""
    cache = getattr(member.room, "_care_read_cache", {})
    key = ("stock_ledger", member.navigation_context, member.room.revision)
    if key in cache:
        return cache[key]
    if threshold_only:
        # The tile may be hidden. Resolve the exact spellings of configured items
        # before decoding unrelated ledger events. The ledger still decides their
        # canonical units, balances, prior stocktakes and missing/estimated use.
        now = timezone.now()
        rows = inventory_ledger.event_rows(member.room, until=now)
        configured = (rows.filter(module="inventory", payload__has_key="minimum")
                      .exclude(payload__minimum=None).exclude(payload__minimum="")
                      .order_by().values_list(JSONTextValue("payload", "item"), flat=True).distinct())
        names = {inventory_ledger.normalized_item(name) for name in configured if name}
        if not names:
            return {"items": [], "issues": [], "events": []}
        label = Case(When(module="inventory", then=JSONTextValue("payload", "item")),
                     default=KeyTextTransform.from_lookup("payload___stock__item"), output_field=TextField())
        spellings = list(rows.order_by().values_list(label, flat=True).distinct()[:501])
        if len(spellings) <= 500:
            matching = [raw for raw in spellings if isinstance(raw, str) and inventory_ledger.normalized_item(raw) in names]
            if len(matching) < len(spellings):
                # This projection is never reused as a complete inventory.
                return _visible_stock_ledger(member, rows.alias(notice_item=label).filter(notice_item__in=matching))
        cache[key] = _visible_stock_ledger(member, rows)
    else:
        cache[key] = _visible_stock_ledger(member)
    return cache[key]


def low_stock_items(member):
    if "inventory" not in services.visible_modules(member) or not any(
            setting.enabled and setting.key == "inventory" for setting in services.read_module_settings(member.room)):
        return []
    return [item for item in current_stock_ledger(member, threshold_only=True)["items"] if item["low"]]


def catalogue_balances(member, products):
    """Registered product cards need balances only when a shown product tracks stock."""
    if not any(product.stock_item for product in products):
        return {}
    return {item['key']: item for item in _visible_stock_ledger(member)['items']}


def stock_view(member):
    result = _visible_stock_ledger(member)
    if not result['items']:
        return result
    visible = set(services.visible_modules(member))
    products = defaultdict(list)
    for product in visible_products(member).exclude(stock_item=''):
        products[inventory_ledger.normalized_item(product.stock_item), product.stock_unit].append(product)
    for item in result['items']:
        from care.reporting.display_values import measure
        shown=measure(item['balance'],item['unit'])
        item['display_value'],item['display_unit']=shown.value,shown.unit
        from care.inventory.packaging import stock_context
        matches = products[item['key']]
        item['context']=stock_context(matches[0] if len(matches)==1 else None,item)
        item['url']=reverse('records',args=[member.room_id])+'?'+urlencode({'module':'inventory','q':item['name']})
        recent = (event for event in reversed(item['events']) if event['module'] in visible)
        item['recent_events'] = [dict(event, url=reverse('record_detail', args=[member.room_id, event['id']]))
                                 for event in islice(recent, 8)]
    return result
