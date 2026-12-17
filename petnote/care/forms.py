import uuid
from datetime import timedelta
from datetime import timezone as utc_timezone
from decimal import Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django import forms
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils import timezone

from django.utils.functional import cached_property

from .breeds import catalogue, choices, picker_data, suggest_size
from .json_inputs import load_json
from .models import Membership, Product, Room
from .modules import MODULES

TIMEZONES = [(x, x) for x in ("Asia/Seoul", "Asia/Tokyo", "UTC", "America/New_York", "America/Los_Angeles", "Europe/London", "Australia/Sydney")]
WEEKDAYS = [(str(i), label) for i, label in enumerate(("월", "화", "수", "목", "금", "토", "일"))]


class DateInput(forms.DateInput):
    input_type = "date"


class LocalDateTimeInput(forms.DateTimeInput):
    input_type = "datetime-local"
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("format", "%Y-%m-%dT%H:%M")
        super().__init__(*args, **kwargs)


class RecordDateTimeField(forms.DateTimeField):
    """An unchanged displayed time retains the stored instant and precision."""
    retained_value = None

    def to_python(self, value):
        if self.retained_value is not None and isinstance(value, str):
            displayed = self.widget.format_value(self.prepare_value(self.retained_value))
            unchanged = {displayed}
            # datetime-local may normalize an exact zero-second value to minutes.
            if '%S' in (getattr(self.widget, 'format', None) or '') and displayed.endswith(':00'):
                unchanged.add(displayed[:-3])
            if value.strip() in unchanged:
                # Resolve this before parsing a naive local time, which also
                # keeps existing instants editable during a repeated DST hour.
                return self.retained_value
        return super().to_python(value)


class PetClassificationForm(forms.ModelForm):
    """Shared pet identity and classification rules for registration and profile edits."""
    breed_key = forms.ChoiceField(label="품종 (선택)", required=False)
    # The enhanced form identifies a fresh manual choice after changing species.
    size_species = forms.CharField(widget=forms.HiddenInput, required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["breed_key"].choices = choices()
        self.fields["maturity"].label = "성장 상태"
        self.fields["maturity"].help_text = "성장 완료를 선택하면 성견·성묘 자료를 참고할 수 있어요."
        self.fields["size"].help_text = "골격과 몸집을 보고 골라 주세요."
        self.initial["size_origin"] = self.instance.size_origin if self.instance.created_at else "auto"

    @cached_property
    def breed_catalog(self):
        return picker_data()

    def clean_name(self):
        value = self.cleaned_data["name"].strip()
        if not value:
            raise ValidationError("이름을 입력해 주세요.")
        return value
    def clean_birth_date(self):
        value = self.cleaned_data.get("birth_date")
        today = timezone.localdate()
        if value and value > today:
            # Changing the room timezone can move the local date back by one day.
            if (self.instance.created_at and value == self.instance.birth_date
                    and value == today + timedelta(days=1)):
                return value
            raise ValidationError("생일은 미래 날짜일 수 없어요.")
        return value

    def clean(self):
        data = super().clean()
        species = data.get("species")
        breed = catalogue().get(data.get("breed_key"))
        previous = self.instance
        changed_species = bool(previous.created_at and previous.species != species)
        if breed and breed["species"] != species:
            self.add_error("breed_key", "동물 종류에 맞는 품종을 선택해 주세요.")
        elif breed:
            data["subspecies"] = breed["ko"]
        elif previous.created_at and data.get("subspecies") == previous.subspecies:
            previous_breed = catalogue().get(previous.breed_key)
            previous_labels = (previous_breed["ko"], *previous_breed.get("former_ko", ())) if previous_breed else ()
            if changed_species or previous.subspecies in previous_labels:
                data["subspecies"] = ""

        if species not in ("dog", "cat"):
            data.update(breed_key="", size="", size_origin="manual")
            return data

        selected = data.get("size", "")
        origin = data.get("size_origin") or "manual"
        if changed_species and selected == previous.size and data.get("size_species") != species:
            # A script-free species change can submit the previous species' frame.
            selected = ""
        if origin == "auto":
            proposed = suggest_size(breed, data.get("sex", "")) if data.get("maturity") == "adult" else ""
            old_suggestion = previous.created_at and previous.size_origin == "auto" and selected == previous.size
            if not selected or old_suggestion or selected == proposed:
                data.update(size=proposed, size_origin="auto" if proposed else "manual")
                return data
        data.update(size=selected, size_origin="manual")
        return data


class RoomForm(PetClassificationForm):
    size_origin = forms.ChoiceField(label="체격 선택 방법", choices=[("auto", "품종 자료로 제안"), ("manual", "직접 선택")], required=False)

    timezone = forms.ChoiceField(label="기록에 사용할 시간대", choices=TIMEZONES, initial="Asia/Seoul")
    use_defaults = forms.BooleanField(label="동물 종류에 맞는 기본 항목 미리 선택", required=False, initial=True)
    version = forms.IntegerField(widget=forms.HiddenInput, required=False)
    class Meta:
        model = Room
        fields = ["name", "species", "breed_key", "subspecies", "sex", "maturity", "size_origin", "size", "birth_date", "timezone", "guest_sensitive"]
        labels = {"name": "반려동물 이름", "species": "동물 종류", "subspecies": "세부 종·품종 (선택)", "size": "체격", "birth_date": "생일 (모르면 비워 두세요)", "sex": "성별", "guest_sensitive": "투약·병원·지출 기록을 모든 구성원과 공유"}
        widgets = {"birth_date": DateInput(), "name": forms.TextInput(attrs={"autocomplete": "off"})}
        help_texts = {"guest_sensitive": "선택하지 않으면 방장과 관리자만 이 기록을 보고 남길 수 있어요.", "size": "체격 구분만으로 적정 체중을 정하지 않아요."}
    def __init__(self, *args, member=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["subspecies"].label = "직접 적을 품종·종류 (선택)"
        if self.instance.pk and self.instance.created_at:
            self.fields.pop("use_defaults", None)
            self.fields["version"].initial = self.instance.settings_version
        if member and member.role != "owner":
            self.fields.pop("guest_sensitive", None)
    def clean(self):
        data = super().clean()
        try:
            ZoneInfo(data.get("timezone", "Asia/Seoul"))
        except (ZoneInfoNotFoundError, ValueError):
            self.add_error("timezone", "선택할 수 없는 시간대예요. 목록에서 다시 골라 주세요.")
        return data


class ProductForm(forms.ModelForm):
    request_token = forms.UUIDField(widget=forms.HiddenInput, required=False, initial=uuid.uuid4)
    version = forms.IntegerField(widget=forms.HiddenInput, required=False)
    class Meta:
        model = Product
        fields = ["name", "brand", "category", "energy", "energy_basis", "grams_per_piece", "protein", "protein_kind", "fat", "fat_kind", "source", "stock_item", "stock_unit", "active"]
        labels = {"name": "제품명", "category": "사용할 기록", "energy": "포장지에 적힌 열량 (선택)", "energy_basis": "열량이 표시된 기준", "grams_per_piece": "개당 무게 (g, 아는 경우만)", "protein": "단백질 (g / 100 g)", "protein_kind": "단백질 표시 방식", "fat": "지방 (g / 100 g)", "fat_kind": "지방 표시 방식", "source": "정보 출처", "active": "기록할 때 이 제품을 선택할 수 있게 하기"}
        help_texts = {"source": "어디서 확인한 정보인지 적어 주세요. 예: 제품 포장지, 제조사 안내", "protein": "포장지에 적힌 100g당 함량을 그대로 적어 주세요. 건물 기준 값은 넣지 마세요.", "active": "꺼도 지난 기록의 영양 정보는 그대로예요."}
        widgets = {"source": forms.TextInput(attrs={"placeholder": "예: 제품 포장지, 확인일 2026-11-03"})}
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["version"].initial = self.instance.version or 1
        self.fields["brand"].label = "브랜드 (선택)"
        self.fields["stock_item"].label = "연결할 재고 품목 이름 (선택)"
        self.fields["stock_item"].help_text = "물품 관리에 등록한 이름과 똑같이 적어 주세요. 연결하면 준 양만큼 재고에서 빠져요. 비우면 연결하지 않아요."
        self.fields["stock_unit"].label = "해당 재고의 기준 단위"
        self.fields["stock_unit"].help_text = "g/kg 재고는 g, ml/L 재고는 ml로 연결해요. 개수와 무게는 개당 무게가 있을 때만 환산해요."
        for key in ("energy", "protein", "fat", "grams_per_piece"):
            self.fields[key].min_value = Decimal("0.001") if key == "grams_per_piece" else Decimal("0")
            self.fields[key].widget.attrs.update({"min": str(self.fields[key].min_value), "step": "0.001"})
        for key in ("protein", "fat"):
            self.fields[key].max_value = Decimal("100")
    def clean(self):
        data = super().clean()
        for key in ("energy", "protein", "fat", "grams_per_piece"):
            value = data.get(key)
            if value is not None and (value < 0 or (key == "grams_per_piece" and value <= 0)):
                self.add_error(key, "0 이상의 값을 입력해 주세요.")
        for key in ("protein", "fat"):
            value = data.get(key)
            if value is not None and value > 100:
                self.add_error(key, "100 g당 성분량은 100 g을 넘을 수 없어요.")
        if any(data.get(key) is not None for key in ("energy", "protein", "fat")) and not data.get("source", "").strip():
            self.add_error("source", "영양 정보의 출처를 함께 입력해 주세요.")
        if bool(data.get("stock_item", "").strip()) != bool(data.get("stock_unit")):
            self.add_error("stock_item", "재고를 연결하려면 품목 이름과 기준 단위를 함께 지정해 주세요.")
        if data.get("stock_item"):
            data["stock_item"] = " ".join(data["stock_item"].split())
        return data


def input_field(spec):
    args = {"label": spec.label, "required": spec.required, "help_text": spec.help}
    if spec.kind == "number":
        return forms.DecimalField(max_digits=12, decimal_places=3, min_value=Decimal(spec.minimum) if spec.minimum is not None else None, max_value=Decimal(spec.maximum), widget=forms.NumberInput(attrs={"step": "0.001", "inputmode": "decimal"}), **args)
    if spec.kind == "choice":
        options = list(spec.choices)
        if not spec.required:
            options.insert(0, ("", "모름·입력하지 않음"))
        return forms.ChoiceField(choices=options, **args)
    if spec.kind == "date":
        return forms.DateField(widget=DateInput(), **args)
    return forms.CharField(max_length=300, strip=True, **args)


class MultilineTextarea(forms.Textarea):
    def value_from_datadict(self, data, files, name):
        # Browsers count LF in a textarea but submit CRLF in an HTML form.
        value = super().value_from_datadict(data, files, name)
        if isinstance(value, str):
            return value.replace("\r\n", "\n").replace("\r", "\n")
        return value


class RecordForm(forms.Form):
    timezone_conflict = "작성 중 기록 시간대가 바뀌었어요. 저장하지 않았으니 입력창을 다시 열고 시각을 확인해 주세요."
    # Older clients and server-side actions may supply an absolute instant instead.
    input_timezone = forms.CharField(required=False, max_length=64, widget=forms.HiddenInput)
    client_key = forms.UUIDField(widget=forms.HiddenInput)
    version = forms.IntegerField(widget=forms.HiddenInput, required=False)
    routine_item = forms.UUIDField(widget=forms.HiddenInput, required=False)
    routine_date = forms.DateField(widget=forms.HiddenInput, required=False)
    occurred_at = RecordDateTimeField(label="기록 시각", widget=LocalDateTimeInput(), input_formats=["%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"])
    status = forms.ChoiceField(label="상태")
    def __init__(self, *args, room, module, member, instance=None, quick=False, simple=False, catalogue_picker=True, **kwargs):
        if instance:
            from care.services.record_visibility import shared_record
            instance = shared_record(member, instance)
        self.simple = simple or bool(instance and instance.payload.get("_schema") == 7)
        self.catalogue_picker = catalogue_picker
        self.server_metadata = {}
        self.quick = quick or self.simple or bool(instance and instance.payload.get("_entry_mode") == "quick")
        self.room, self.spec, self.member, self.instance = room, MODULES[module], member, instance
        initial = kwargs.setdefault("initial", {})
        initial.setdefault("client_key", instance.client_key if instance else uuid.uuid4())
        initial.setdefault("input_timezone", room.timezone)
        initial.setdefault("occurred_at", timezone.localtime(instance.occurred_at if instance else timezone.now()))
        initial.setdefault("status", instance.status if instance else "done")
        if module == "shedding" and not instance and not self.simple:
            initial["status"] = "active"
            initial.setdefault("kind", "feather" if room.species == "bird" else "molt" if room.species in ("reptile", "amphibian") else "fur")
        if instance:
            initial.update(instance.payload)
            initial.update({"version": instance.version, "note": instance.note, "performer": instance.performer_id, "ended_at": timezone.localtime(instance.ended_at) if instance.ended_at else None})
            if instance.payload.get("product_id"):
                initial["product"] = instance.payload["product_id"]
        else:
            initial.setdefault("performer", member.pk)
            defaults = {"unit": "kg" if module == "weight" else "g" if module in ("meal", "treat") else "ml" if module == "water" else "C" if module == "environment" else "piece" if module == "inventory" else "mg", "distance_unit": "km", "currency": "KRW", "condition": "unknown", "reaction": "unknown", "result": "given"}
            for k, v in defaults.items():
                initial.setdefault(k, v)
        super().__init__(*args, **kwargs)
        state_names = {"done": "완료", "active": "진행 중", "planned": "예정"}
        self.fields["status"].choices = [(s, state_names[s]) for s in self.spec.statuses]
        if len(self.spec.statuses) == 1:
            self.fields["status"].widget = forms.HiddenInput()
        if module in ("walk", "play", "training", "shedding"):
            self.fields["ended_at"] = RecordDateTimeField(label="종료 시각 (선택)", required=False, widget=LocalDateTimeInput(), help_text="아직 진행 중이면 비워 두세요.")
        if instance:
            self.fields['occurred_at'].retained_value = instance.occurred_at
            if 'ended_at' in self.fields:
                self.fields['ended_at'].retained_value = instance.ended_at
        if module in ("meal", "treat"):
            original = instance.payload.get("product_id") if instance else None
            selected = Q(active=True, category__in=(module, "both"))
            if original:
                selected |= Q(pk=original, category__in=("meal", "treat", "both"))
            products = Product.objects.filter(room=room).filter(selected)
            self.fields["product"] = forms.ModelChoiceField(label="저장한 제품 선택", queryset=products.order_by("name"), required=False, empty_label="제품을 고르지 않고 기록", help_text="영양 정보를 모르면 열량 없이 기록만 저장돼요.")
        for spec in self.spec.fields:
            self.fields[spec.key] = input_field(spec)
        if module in ("meal", "treat") and instance:
            self.fields["refresh_product"] = forms.BooleanField(label="현재 제품 영양 정보로 다시 계산", required=False, help_text="선택하지 않으면 기록할 때의 제품 정보를 그대로 써요.")
        if module in ("meal", "treat") and instance and instance.payload.get("_stock"):
            self.fields["refresh_stock"] = forms.BooleanField(label="현재 제품의 재고 연결로 바꾸기", required=False, help_text="선택하지 않으면 원래 연결한 품목에서 양만 바꿔요.")
        if room.species not in ("dog", "cat") and module == "weight":
            self.fields.pop("bcs", None)
            self.fields.pop("bcs_by", None)
            self.fields.pop("bcs_adult", None)
        participants = Membership.objects.filter(room=room)
        participants = participants.filter(Q(active=True) | Q(pk=instance.performer_id)) if instance and instance.performer_id else participants.filter(active=True)
        self.fields["performer"] = forms.ModelChoiceField(label="담당자 (선택)", queryset=participants.order_by("display_name"), required=False, empty_label="지정하지 않음", help_text="비워 두면 내 이름으로 남아요.")
        self.fields["note"] = forms.CharField(label="메모 (선택)", max_length=2000, required=False, widget=MultilineTextarea(attrs={"rows": 3}))
        if instance:
            self.fields["edit_reason"] = forms.CharField(label="수정 이유 (선택)", max_length=300, required=False)
            if instance.payload.get('_provenance', {}).get('source') == 'automatic':
                self.fields['confirm_performed'] = forms.BooleanField(label='실제로 했어요', required=False,
                    help_text='적힌 내용대로 실제로 했다면 선택해 주세요. 값만 고칠 때는 비워 두세요.')
        if self.quick:
            optional = {
                "meal": ("quantity",), "treat": ("quantity",),
                "play": ("kind", "minutes"), "training": ("skill", "minutes"),
                "cleaning": ("task",), "observation": ("detail",),
            }.get(module, ())
            for key in optional:
                self.fields[key].required = False
            self.fields["occurred_at"].label = "기록 시각"
            self.fields["performer"].label = "담당자"
        if self.simple:
            if module == "water" and not instance:
                self.initial.setdefault("kind", "replace")
            elif module == "toilet":
                self.initial.setdefault("kind", "observed")
                self.initial.setdefault("condition", "unknown")
            elif module == "play":
                self.initial.setdefault("reaction", "unknown")
                self.fields["reaction"].required = False
            elif module == "medication":
                self.fields["routine_title"] = forms.CharField(label="약·영양제 이름", max_length=100, required=False, help_text="이름만 적어도 돼요. 용량은 상세 입력에 남길 수 있어요.")
                for key in ("medicine", "dose", "unit", "instruction"):
                    self.fields[key].required = False
                self.fields["unit"].choices = [("", "입력하지 않음"), *self.fields["unit"].choices]
                if not instance:
                    self.initial["unit"] = ""
            elif module == "sleep":
                self.fields["minutes"].required = False
                self.fields["minutes"].label = "직접 확인한 시간 (분, 선택)"
                self.fields["minutes"].help_text = "알림만 확인했다면 비워 두세요."
                self.initial.setdefault("kind", "rest")
                self.fields["routine_title"] = forms.CharField(label="알림 이름 (선택)", max_length=100, required=False)
            elif module == "observation":
                self.fields["detail"].required = False
                self.fields["detail"].label = "관찰한 내용 (선택)"
                self.fields["detail"].widget = MultilineTextarea(attrs={"rows": 3})
                for key,value in (("category", "other"), ("condition", "unknown")):
                    self.initial.setdefault(key,value)
                    self.fields[key].required = False
                self.fields["note"].widget = forms.HiddenInput()
            elif module == "shedding":
                self.initial.setdefault("kind", "feather" if room.species == "bird" else "molt" if room.species in ("reptile", "amphibian") else "fur")
                self.initial["status"] = "done"
                self.fields["status"].widget = forms.HiddenInput()
                self.fields["ended_at"].widget = forms.HiddenInput()
        if module == "medication":
            planned = (self.data.get("status") if self.is_bound else initial.get("status")) == "planned"
            outcomes = [("given", "투약 예정" if planned else "투약함"), ("skipped", "투약하지 못함")]
            if instance is None:
                self.initial["result"] = ""
                outcomes.insert(0, ("", "투약 여부 선택"))
            self.fields["result"].choices = outcomes
        if module == "reproduction":
            self.fields["kind"].initial = "growth"
            if not instance or instance.payload.get("kind") != "egg":
                self.fields["eggs"].widget = forms.HiddenInput()
            if not instance or instance.payload.get("kind") not in ("heat", "egg"):
                # Legacy values remain accepted by the field for old clients, but are not offered for new entry.
                self.fields["kind"].widget.choices = [(v, label) for v, label in self.fields["kind"].choices if v not in ("heat", "egg")]

        from care.inventory.supplies import install_record_fields
        install_record_fields(self)

        # Optional evidence stays available without making everyday entry longer.
        optional = {
            "meal": {"consumed"}, "treat": {"consumed", "reason"},
            "play": {"reaction"}, "training": {"attempts", "successes"},
            "weight": {"bcs", "bcs_by", "bcs_adult"},
            "medication": {"medicine", "dose", "unit", "instruction"},
        }.get(module, set()) if self.simple else set()
        self.detail_field_names = optional & set(self.fields)

    def primary_visible_fields(self):
        return [field for field in self.visible_fields() if field.name not in self.detail_field_names]

    def detail_visible_fields(self):
        return [field for field in self.visible_fields() if field.name in self.detail_field_names]

    def detail_has_errors(self):
        return any(field.errors for field in self.detail_visible_fields())

    def clean_occurred_at(self):
        value = self.cleaned_data["occurred_at"]
        if not 1970 <= value.year < 9999:
            raise ValidationError("기록 날짜는 1970년 이후의 올바른 날짜로 입력해 주세요.")
        return value

    def clean_ended_at(self):
        value = self.cleaned_data.get("ended_at")
        if value and not 1970 <= value.year < 9999:
            raise ValidationError("종료 날짜를 다시 확인해 주세요.")
        return value

    def clean(self):
        data = super().clean()
        if data.get("input_timezone") and data["input_timezone"] != self.room.timezone:
            raise ValidationError(self.timezone_conflict)
        status = data.get("status")
        occurred = data.get("occurred_at")
        if self.quick and not self.instance and self.spec.key == "sleep" and occurred and data.get("minutes"):
            occurred = (occurred.astimezone(utc_timezone.utc) - timedelta(minutes=float(data["minutes"]))).astimezone(occurred.tzinfo)
            data["occurred_at"] = occurred
            if occurred.astimezone(ZoneInfo(self.room.timezone)).year < 1970:
                self.add_error("minutes", "수면·휴식 시작이 1970년 이전이에요. 기록 시각과 시간을 확인해 주세요.")
        ended = data.get("ended_at")
        now = timezone.now()
        if occurred:
            if status != "planned" and occurred > now + timedelta(minutes=1):
                self.add_error("occurred_at", "이미 한 활동은 미래 시각으로 기록할 수 없어요.")
            if status == "planned" and occurred > now + timedelta(days=3660):
                self.add_error("occurred_at", "예정일이 너무 멀어요. 입력한 날짜를 확인해 주세요.")
        if ended:
            if occurred and ended < occurred:
                self.add_error("ended_at", "끝난 시각을 시작한 시각보다 늦게 입력해 주세요.")
            if ended > now + timedelta(minutes=1):
                self.add_error("ended_at", "종료 시각은 미래일 수 없어요.")
            if status != "done":
                self.add_error("ended_at", "종료 시각을 입력하려면 완료 상태로 바꿔 주세요.")
        key = self.spec.key
        if key in ("meal", "treat"):
            if not self.quick and not data.get("product") and not data.get("food_name"):
                self.add_error("food_name", "제품을 선택하거나 먹이 이름을 입력해 주세요.")
            if data.get("consumed") is not None and data.get("quantity") is not None and data["consumed"] > data["quantity"]:
                self.add_error("consumed", "먹은 양이 준 양보다 많아요. 두 값을 다시 확인해 주세요.")
            if ('confirm_performed' in self.fields and data.get('consumed') is not None
                    and not data.get('confirm_performed')):
                self.add_error('confirm_performed', '실제로 먹은 양을 남기려면 직접 확인 체크와 시각도 함께 입력해 주세요.')
        if key in ("walk", "play", "training") and status == "done":
            if occurred and ended and ended >= occurred:
                duration = Decimal(str((ended.astimezone(utc_timezone.utc) - occurred.astimezone(utc_timezone.utc)).total_seconds())) / Decimal(60)
                data["minutes"] = duration.quantize(Decimal("0.001"))
                if data["minutes"] <= 0 or duration > 1440:
                    self.add_error("ended_at", "활동 시간이 너무 짧거나 24시간을 넘어요. 시작과 종료 시각을 확인해 주세요.")
            if not self.quick and (not data.get("minutes") or data["minutes"] <= 0):
                self.add_error("minutes", "완료한 활동의 시간 또는 종료 시각을 입력해 주세요.")
        if key in ("walk", "play", "training") and status == "active":
            data["minutes"] = None
        if self.simple:
            if key == "medication":
                if not data.get("routine_title") and not data.get("medicine"):
                    self.add_error("routine_title", "약·영양제 이름을 입력해 주세요.")
                if data.get("dose") is not None and not data.get("unit"):
                    self.add_error("unit", "확인한 용량의 단위를 골라 주세요.")
                data["routine_title"] = data.get("routine_title") or data.get("medicine", "")
            elif key == "observation":
                data["category"] = data.get("category") or "other"
                data["condition"] = data.get("condition") or "unknown"
                if data["condition"] == "unknown" and not data.get("detail"):
                    self.add_error("detail", "관찰 상태를 고르거나 내용을 남겨 주세요.")
            elif key == "shedding":
                if status != "done":
                    self.add_error("status", "관찰 기록은 완료 상태로 남겨 주세요. 이전 진행 기록은 기존 상세에서 종료할 수 있어요.")
                data["ended_at"] = None
        if key == "water" and data.get("kind") == "measured" and data.get("amount") is None:
            self.add_error("amount", "마신 물의 양을 입력해 주세요.")
        if key == 'water' and data.get('kind') == 'measured' and 'confirm_performed' in self.fields and not data.get('confirm_performed'):
            self.add_error('confirm_performed', '마신 물의 양을 남기려면 직접 확인 체크와 시각도 함께 입력해 주세요.')
        if key == "sleep" and occurred and data.get("minutes"):
            if occurred.astimezone(utc_timezone.utc) + timedelta(minutes=float(data["minutes"])) > now + timedelta(minutes=1):
                self.add_error("minutes", "입력한 대로면 아직 끝나지 않은 수면·휴식이에요. 시작 시각과 시간을 확인해 주세요.")
        if key == "training":
            attempts, successes = data.get("attempts"), data.get("successes")
            if (attempts is None) != (successes is None):
                self.add_error("attempts", "성공률을 기록하려면 시도·성공 횟수를 함께 입력해 주세요.")
            if attempts is not None and successes is not None and successes > attempts:
                self.add_error("successes", "성공 횟수는 시도 횟수를 넘을 수 없어요.")
            for k in ("attempts", "successes"):
                if data.get(k) is not None and data[k] % 1:
                    self.add_error(k, "횟수는 정수로 입력해 주세요.")
        if key == "weight" and data.get("bcs") and not data.get("bcs_by"):
            self.add_error("bcs_by", "BCS를 누가 평가했는지 선택해 주세요.")
        if key == "weight" and data.get("bcs_adult") and (not data.get("bcs") or data.get("bcs_by") != "vet"):
            self.add_error("bcs_adult", "같은 진료에서 수의사가 확인한 체형 점수와 평가자를 함께 선택해 주세요.")
        if key == "medication" and status == "planned" and data.get("result") == "skipped":
            self.add_error("result", "예정은 실제 투약 여부와 구분해 주세요.")
        if key == "environment":
            units = {"temperature": ("C", "F"), "humidity": ("percent",), "light": ("hours",), "ph": ("ph",)}
            metric, unit, value = data.get("metric"), data.get("unit"), data.get("value")
            if metric and unit not in units[metric]:
                self.add_error("unit", "선택한 측정 항목에 맞는 단위로 바꿔 주세요.")
            limit = {"humidity": (0, 100), "light": (0, 24), "ph": (0, 14)}.get(metric)
            if limit and value is not None and not limit[0] <= value <= limit[1]:
                self.add_error("value", "이 항목에 넣을 수 있는 값이 아니에요. 값과 단위를 다시 확인해 주세요.")
            data["location"] = data.get("location") or "기본 공간"
        if key == "reproduction":
            if data.get("kind") not in (None, "heat", "egg") and not data.get("detail"):
                self.add_error("detail", "무엇이 달라졌는지 짧게 남겨 주세요.")
            eggs = data.get("eggs")
            if data.get("kind") == "egg" and eggs is None:
                self.add_error("eggs", "관찰한 알 개수를 입력해 주세요.")
            if eggs is not None and eggs % 1:
                self.add_error("eggs", "알 개수는 정수로 입력해 주세요.")
            if data.get("kind") != "egg":
                data["eggs"] = None
        if key == "inventory":
            if data.get("unit") == "piece":
                for field in ("quantity", "minimum"):
                    if data.get(field) is not None and data[field] % 1:
                        self.add_error(field, "개수는 정수로 입력해 주세요. 나누어 쓰는 양은 무게나 부피 단위를 골라 주세요.")
            if data.get("movement") in ("in", "out") and data.get("quantity") == 0:
                self.add_error("quantity", "들어오거나 사용한 수량을 0보다 크게 입력해 주세요.")
        if key == "expense" and data.get("currency") in ("KRW", "JPY") and data.get("amount") is not None and data["amount"] % 1:
            self.add_error("amount", "원·엔 금액은 정수로 입력해 주세요.")
        from care.inventory.supplies import clean_record
        return clean_record(self, data)

    def cleaned_payload(self):
        result = {"_entry_mode": "quick"} if self.quick else {}
        if self.instance:
            for key in ("_schema", "_entry_kind", "_preset", "_stock", "_gps", "_schedule", "_supply", "_provenance"):
                if key in self.instance.payload:
                    result[key] = self.instance.payload[key]
        if self.simple:
            result["_schema"] = 7
            if self.spec.key == "medication":
                result.update(_entry_kind="routine", routine_title=self.cleaned_data.get("routine_title", ""))
            elif self.spec.key == "sleep" and self.cleaned_data.get("minutes") is None:
                result.update(_entry_kind="schedule", routine_title=self.cleaned_data.get("routine_title", ""))
            elif self.spec.key == "sleep":
                result.pop("_entry_kind", None)
            elif self.spec.key == "shedding":
                result["_entry_kind"] = "observation"
            elif self.spec.key == "observation":
                result["_entry_kind"] = "note"
        for key,value in self.server_metadata.items():
            if key in ("_schema", "_entry_kind", "_preset", "_stock", "_gps", "_schedule", "_provenance"):
                result[key] = value
        result.setdefault("_provenance", {"source": "manual", "time_basis": "actual"})
        marker = getattr(self, "cadence_marker", None) or (self.instance.payload.get("_cadence_id") if self.instance else None)
        if marker:
            result["_cadence_id"] = str(marker)
        for spec in self.spec.fields:
            value = self.cleaned_data.get(spec.key)
            if spec.key == "bcs_adult" and not value:
                continue
            if isinstance(value, Decimal):
                value = str(value)
            elif hasattr(value, "isoformat"):
                value = value.isoformat()
            result[spec.key] = value
        if self.spec.key in ("meal", "treat"):
            product = self.cleaned_data.get("product")
            result["product_id"] = str(product.pk) if product else None
            if product:
                result["food_name"] = product.name
        from care.inventory.supplies import record_payload
        return record_payload(self, result)


class InvitationForm(forms.Form):
    request_token = forms.UUIDField(widget=forms.HiddenInput, required=False, initial=uuid.uuid4)
    replace_key = forms.CharField(widget=forms.HiddenInput, required=False, max_length=64)
    hours = forms.TypedChoiceField(label="링크 유효기간", choices=[("1", "1시간"), ("24", "24시간"), ("168", "7일")], coerce=int, initial=168)
    max_uses = forms.IntegerField(label="링크로 참여할 수 있는 인원", min_value=1, max_value=100, initial=10)


class JoinForm(forms.Form):
    token = forms.CharField(max_length=120, min_length=32, widget=forms.HiddenInput)
    display_name = forms.CharField(label="다른 구성원에게 보일 이름", max_length=40, min_length=1, strip=True)
    agree = forms.BooleanField(label="공유되는 정보를 확인했고 함께 돌보는 데 동의해요")


class CancelForm(forms.Form):
    version = forms.IntegerField(widget=forms.HiddenInput, min_value=1)
    reason = forms.CharField(label="취소 이유", max_length=300, min_length=1, widget=MultilineTextarea(attrs={"rows": 2}))


class RoutineForm(forms.Form):
    request_token = forms.UUIDField(widget=forms.HiddenInput, required=False, initial=uuid.uuid4)
    start_date = forms.DateField(label="시작일", widget=DateInput(), required=False)
    end_date = forms.DateField(label="종료일 (선택)", widget=DateInput(), required=False)
    note = forms.CharField(label="메모 (선택)", max_length=1000, required=False, widget=MultilineTextarea(attrs={"rows": 3}))
    name = forms.CharField(label="루틴 이름", max_length=80)
    at = forms.TimeField(label="예정 시간", widget=forms.TimeInput(attrs={"type": "time"}, format="%H:%M"))
    weekdays = forms.MultipleChoiceField(label="반복 요일", choices=WEEKDAYS, widget=forms.CheckboxSelectMultiple, initial=[str(i) for i in range(7)])
    assignee = forms.ModelChoiceField(label="담당자 (선택)", queryset=Membership.objects.none(), required=False, empty_label="함께 담당")
    modules = forms.MultipleChoiceField(label="함께 확인할 활동", choices=(), widget=forms.CheckboxSelectMultiple)
    active = forms.BooleanField(label="이 루틴 사용", required=False, initial=True)
    version = forms.IntegerField(widget=forms.HiddenInput, required=False)
    module_order = forms.CharField(widget=forms.HiddenInput, required=False, max_length=2048)
    def __init__(self, *args, room, visible_keys, instance=None, **kwargs):
        self.room, self.instance = room, instance
        if instance:
            kwargs.setdefault("initial", {}).update({"name": instance.name, "at": instance.at, "weekdays": [str(x) for x in instance.weekdays], "assignee": instance.assignee_id, "modules": list(instance.items.filter(active=True).values_list("module", flat=True)), "active": instance.active, "version": instance.version})
        super().__init__(*args, **kwargs)
        enabled = set(room.module_settings.filter(enabled=True).values_list("key", flat=True))
        if instance:
            enabled |= set(instance.items.filter(active=True).values_list("module", flat=True))
        from .modules import RETIRED_MODULES
        legacy = set(instance.items.values_list("module", flat=True)) if instance else set()
        allowed = (enabled & set(visible_keys)) - (set(RETIRED_MODULES) - legacy)
        self.fields["modules"].choices = [(k, m.name) for k, m in MODULES.items() if k in allowed]
        self.fields["assignee"].queryset = room.members.filter(active=True).order_by("display_name")
        from .models import RecordPreset
        from .services import local_date
        current_preset = None
        if instance:
            current_preset = instance.items.filter(active=True, preset__room=room).filter(
                Q(preset__product__isnull=True) | Q(preset__product__room=room)
            ).values_list("preset_id", flat=True).first()
        presets = RecordPreset.objects.filter(room=room, module__in=allowed).filter(
            Q(product__isnull=True) | Q(product__room=room)).filter(Q(active=True) | Q(pk=current_preset))
        self.fields["preset"] = forms.ModelChoiceField(label="함께 쓸 프리셋 (선택)", queryset=presets, required=False, empty_label="완료할 때 선택", initial=current_preset, help_text="여러 활동을 묶으면 선택한 프리셋과 같은 활동에만 적용해요.")
        self.initial.setdefault("start_date", instance.start_date if instance else local_date(room))
        self.initial.setdefault("end_date", instance.end_date if instance else None)
        self.initial.setdefault("note", instance.note if instance else "")
        if instance:
            self.fields["start_date"].disabled = True
            self.fields["start_date"].help_text = "지난 일정을 지키려고 시작일은 바꿀 수 없어요. 다른 기간은 새 루틴으로 만들어 주세요."
    def clean(self):
        data = super().clean()
        values = data.get("modules", [])
        if len(values) != len(set(values)):
            self.add_error("modules", "같은 활동은 한 번만 선택해 주세요.")
        raw = data.get("module_order")
        if raw:
            try:
                order = load_json(raw)
                if not isinstance(order, list) or len(order) != len(values) or set(order) != set(values):
                    raise ValueError()
                data["modules"] = order
            except (ValueError, TypeError):
                self.add_error("modules", "활동 순서를 다시 확인해 주세요.")
        if data.get("assignee") and data["assignee"].room_id != self.room.pk:
            self.add_error("assignee", "이 공간의 구성원만 지정할 수 있어요.")
        from .services import local_date
        data["start_date"] = data.get("start_date") or (self.instance.start_date if self.instance else local_date(self.room))
        if data.get("end_date") and data["end_date"] < data["start_date"]:
            self.add_error("end_date", "종료일은 시작일과 같거나 뒤여야 해요.")
        if data.get("preset") and data["preset"].module not in values:
            self.add_error("preset", "선택한 활동에 맞는 프리셋을 골라 주세요.")
        return data


class StatsFilterForm(forms.Form):
    start = forms.DateField(label="시작일", widget=DateInput())
    end = forms.DateField(label="종료일", widget=DateInput())
    def clean(self):
        data = super().clean()
        start, end = data.get("start"), data.get("end")
        for field, value in (("start", start), ("end", end)):
            if value and value.year < 1970:
                self.add_error(field, "통계 날짜는 1970년 이후로 선택해 주세요.")
        if start and end:
            if end < start:
                self.add_error("end", "종료일을 시작일과 같거나 뒤의 날짜로 선택해 주세요.")
            elif (end - start).days > 365:
                self.add_error("end", "한 번에 최대 366일을 조회할 수 있어요.")
            if end > timezone.localdate():
                self.add_error("end", "통계 종료일은 오늘까지 선택할 수 있어요.")
        return data
