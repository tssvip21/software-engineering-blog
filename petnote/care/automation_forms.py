"""Small forms for explicit automation opt-in and a typed correction value."""
import uuid
from copy import deepcopy
from datetime import timedelta

from django import forms
from django.utils import timezone

from care.forms import RecordForm
from care.models import RecordPreset
from care.services.automation import AUTOMATIC_FIELDS
from care.services.presets import visible_presets


class AutomationRuleForm(forms.Form):
    enabled = forms.BooleanField(label="이 루틴 항목을 자동으로 기록", required=False)
    preset = forms.ModelChoiceField(label="반복할 저장 설정", queryset=RecordPreset.objects.none(), required=False)
    version = forms.IntegerField(required=False, widget=forms.HiddenInput)

    def __init__(self, *args, member, item, rule=None, **kwargs):
        initial = kwargs.setdefault("initial", {})
        latest = rule.versions.last() if rule else None
        initial.update(enabled=bool(rule and rule.enabled), version=rule.version if rule else 0,
                       preset=latest.snapshot.get("preset", {}).get("id") if latest else item.preset_id)
        super().__init__(*args, **kwargs)
        self.fields["preset"].queryset = visible_presets(member).filter(module=item.module, active=True)
        self.fields["preset"].help_text = "저장한 양과 종류를 반복해요. 실제 섭취나 수행을 확인한 기록과 구분돼요."

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("enabled") and not cleaned.get("preset"):
            self.add_error("preset", "반복할 저장 설정을 선택해 주세요.")
        return cleaned


class AutomaticBulkCorrectionForm(forms.Form):
    start = forms.DateField(label="시작일", widget=forms.DateInput(attrs={"type": "date"}))
    end = forms.DateField(label="종료일", widget=forms.DateInput(attrs={"type": "date"}))
    field = forms.ChoiceField(widget=forms.HiddenInput)
    new_value = forms.CharField(label="바꿀 값")
    include_modified = forms.BooleanField(label="이미 개별 수정하거나 직접 확인한 회차도 포함", required=False)
    update_future = forms.BooleanField(label="이 자동 기록의 앞으로 사용할 값도 함께 변경", required=False,
                                      help_text="다른 루틴에서 쓰는 저장 설정에는 영향을 주지 않아요.")
    reason = forms.CharField(label="수정 이유", max_length=300, initial="자동 기록 설정 오류 정정")
    request_token = forms.UUIDField(widget=forms.HiddenInput, initial=uuid.uuid4)

    def __init__(self, *args, member, rule, selected_field=None, **kwargs):
        today = timezone.localdate()
        initial = kwargs.setdefault("initial", {})
        initial.setdefault("start", today-timedelta(days=6))
        initial.setdefault("end", today)
        module = rule.item.module
        allowed = AUTOMATIC_FIELDS[module]
        selected_field = selected_field if selected_field in allowed else ("quantity" if "quantity" in allowed else allowed[0])
        initial["field"] = selected_field
        super().__init__(*args, **kwargs)
        record = RecordForm(room=member.room, module=module, member=member, simple=True, catalogue_picker=False)
        self.field_choices = [(name, record.fields[name].label) for name in allowed]
        self.fields["field"].choices = self.field_choices
        self.fields["new_value"] = deepcopy(record.fields[selected_field])
        self.fields["new_value"].label = record.fields[selected_field].label + " → 바꿀 값"
        self.fields["new_value"].required = selected_field not in ("product", "container", "reason", "used_quantity", "used_unit")
        if module == "water" and selected_field == "kind":
            self.fields["new_value"].choices = [("replace", "물 교체"), ("refill", "물 보충")]
        self.selected_field = selected_field


class ConfirmAutomaticForm(forms.Form):
    actual_at = forms.DateTimeField(label="직접 수행한 실제 시각", widget=forms.DateTimeInput(attrs={"type": "datetime-local"}))
    version = forms.IntegerField(widget=forms.HiddenInput)

    @classmethod
    def for_occurrence(cls, occurrence, data=None):
        from care.services.automation import occurrence_timezone
        zone = occurrence_timezone(occurrence)
        now = timezone.now().astimezone(zone)
        at = occurrence.activity.occurred_at.astimezone(zone) if occurrence.state == "confirmed" else (
            now if occurrence.day == now.date() else None)
        initial = {"version": occurrence.activity.version}
        if at:
            initial["actual_at"] = at.strftime("%Y-%m-%dT%H:%M:%S")
        form = cls(data, initial=initial)
        form.zone, form.initial_instant = zone, at
        form.fields["actual_at"].help_text = f"이 회차의 시간대는 {zone}예요."
        return form

    def full_clean(self):
        # datetime-local and offset-free JSON use the zone that generated this occurrence.
        with timezone.override(getattr(self, "zone", timezone.get_current_timezone())):
            super().full_clean()
