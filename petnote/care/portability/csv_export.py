"""Human-readable, spreadsheet-safe Korean CSV using the record reader's permissions."""
import csv
import io
import json
import time
import unicodedata
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db import transaction

from care import services
from care.inventory.supplies import filter_rows, hidden_stock_names, visible_records
from care.models import Activity
from care.modules import MODULES
from care.portability.access import lock_export_member
from care.portability.archive import EMAIL, MAX_BYTES, budget
from care.reporting.stats import bounds


def safe_cell(value):
    text = str(value)
    if "@" in text:
        text = EMAIL.sub("[이메일 제외]", text)
    # Spreadsheet imports may strip control characters, an extra BOM, or spaces.
    first = next((c for c in text if not c.isspace() and unicodedata.category(c) not in ("Cc", "Cf")), "")
    if unicodedata.normalize("NFKC", first) in ("=", "+", "-", "@") or text.startswith(("\t", "\r", "\n")):
        return "'" + text
    return text


@transaction.atomic
def records_csv(member, start, end, module):
    started = time.monotonic()
    member = lock_export_member(member)
    if start > end or (end - start).days > 3659 or end.year >= 9999:
        raise ValidationError("시작일과 종료일을 확인해 주세요. 한 번에 10년까지 선택할 수 있어요.")
    hidden = hidden_stock_names(member)
    low, high = bounds(member.room, start, end)
    query = visible_records(member, Activity.objects.filter(occurred_at__gte=low, occurred_at__lt=high),
                            hidden_names=hidden)
    if module:
        services.require_module(member, module)
        query = query.filter(module=module)
    output = io.BytesIO()
    output.write(b"\xef\xbb\xbf")
    stream = io.TextIOWrapper(output, encoding="utf-8", newline="", write_through=True)
    writer = csv.writer(stream)
    writer.writerow(["반려동물", "기능", "기록 시각", "종료 시각", "상태", "출처", "시각 기준",
                     "입력값과 단위", "메모", "취소 여부", "취소 이유"])
    zone = ZoneInfo(member.room.timezone)
    rows = query.order_by("occurred_at", "pk")[:10001].iterator(chunk_size=128)
    from itertools import islice
    count = 0
    while batch := list(islice(rows, 128)):
        count += len(batch)
        if count > 10000:
            raise ValidationError("한 번에 10,000건까지 받을 수 있어요. 기간을 나눠 주세요.")
        for row in filter_rows(member, batch, hidden_names=hidden):
            spec = MODULES[row.module]
            data = row.payload or {}
            fields = {}
            for field in spec.fields:
                if field.key in data and data[field.key] is not None:
                    value = data[field.key]
                    fields[field.label] = dict(field.choices).get(str(value), value) if field.choices else value
            for key, label in (("routine_title", "루틴 이름"), ("used_quantity", "사용량"), ("used_unit", "사용 단위")):
                if data.get(key) is not None:
                    fields[label] = data[key]
            prov = data.get("_provenance") or {}
            origin = {"automatic": "자동 생성·미확인", "confirmed": "자동 생성 후 직접 확인"}.get(prov.get("source"), "직접 입력")
            values = [member.room.name, spec.name, row.occurred_at.astimezone(zone).isoformat(),
                      row.ended_at.astimezone(zone).isoformat() if row.ended_at else "", row.get_status_display(), origin,
                      "예정 시각" if prov.get("time_basis") == "scheduled" or row.status == "planned" else "기록 시각",
                      json.dumps(fields, ensure_ascii=False), row.note, "취소" if row.voided else "유효", row.void_reason]
            writer.writerow([safe_cell(v) for v in values])
        budget(started)
        if output.tell() > MAX_BYTES:
            raise ValidationError("파일 크기 한도를 초과했어요. 기간을 나눠 주세요.")
    stream.detach()
    return output.getvalue()
