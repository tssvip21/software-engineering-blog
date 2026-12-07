"""Per-membership choices for on-site notices; existing memberships receive all types."""
from django.core.exceptions import ValidationError
from django.db import transaction

from care import services

NOTICE_TYPES = {
    "routine": "내 담당 루틴",
    "cadence": "완료 후 간격 알림",
    "record": "등록한 예정 기록",
    "stock": "재고 부족",
}


def selection(member):
    return [key for key in NOTICE_TYPES if key not in member.muted_notice_types]


def preference_state(member):
    return "".join("1" if value else "0" for value in
                   (member.notices_enabled, *(key in selection(member) for key in NOTICE_TYPES)))


@transaction.atomic
def save_notice_choices(member, enabled, selected, previous):
    member = services.fresh_member(member)
    if type(enabled) is not bool or len(selected) != len(set(selected)) or set(selected) - NOTICE_TYPES.keys():
        raise ValidationError("표시할 알림 종류를 다시 선택해 주세요.")
    muted = [key for key in NOTICE_TYPES if key not in selected]
    if member.notices_enabled == enabled and member.muted_notice_types == muted:
        return member
    if previous != preference_state(member):
        raise services.Conflict("다른 화면에서 설정이 바뀌었어요. 최신 설정을 확인한 뒤 다시 저장해 주세요.")
    member.notices_enabled = enabled
    member.muted_notice_types = muted
    member.save(update_fields=["notices_enabled", "muted_notice_types"])
    from care.services.common import bump
    bump(member.room, member, "member.preferences.updated")
    return member
