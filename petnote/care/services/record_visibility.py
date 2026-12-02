"""Project text copied from a routine according to the reader's access on the recorded date."""
from copy import copy
from datetime import date
from uuid import UUID

from care import services
from care.models import Activity, RoutineVersion
from care.modules import record_input_payload

SHARED_TITLE = '공유된 루틴 활동'


def _item_id(marker):
    if not isinstance(marker, dict):
        return None
    try:
        return UUID(str(marker.get('item_id') or marker.get('routine_item')))
    except (TypeError, ValueError):
        return None


def prepare_routine_versions(member, payloads):
    """Fetch each relevant item's historical versions once for this batch or GET request."""
    cache = getattr(member.room, '_care_read_cache', None)
    key = ('shared_record_routines', member.room_id)
    versions = cache.setdefault(key, {}) if cache is not None else {}
    if member.can_manage or member.room.guest_sensitive:
        return versions
    items = {_item_id(payload.get('_schedule')) for module, payload in payloads
             if module in ('sleep', 'medication') and isinstance(payload, dict) and '_schedule' in payload}
    missing = items.difference(versions, {None})
    if missing:
        versions.update((item, []) for item in missing)
        query = (RoutineVersion.objects.filter(routine__room_id=member.room_id, routine__items__id__in=missing)
                 .order_by('-effective_on', '-id').values_list('routine__items__id', 'effective_on', 'created_at', 'snapshot'))
        for item, effective_on, created_at, snapshot in query:
            versions[item].append((effective_on, created_at, snapshot))
    return versions


def _version_for(member, marker, module, versions, recorded_at):
    item = _item_id(marker)
    if item is None:
        return None
    try:
        day = date.fromisoformat(marker['date'])
    except (KeyError, TypeError, ValueError):
        return None
    if versions is None:
        versions = prepare_routine_versions(member, [(module, {'_schedule': marker})])
    # A routine can be edited more than once on one date. Later edits must
    # not make an already copied private label or note publicly readable.
    for effective_on, created_at, snapshot in versions.get(item, ()):
        if effective_on <= day and (recorded_at is None or created_at <= recorded_at):
            entries = snapshot.get('items') if isinstance(snapshot, dict) else None
            if isinstance(entries, list) and any(
                    isinstance(entry, dict) and entry.get('id') == str(item) and entry.get('module') == module
                    for entry in entries):
                return snapshot
            break
    return None


def shared_record_text(member, module, raw_payload, note, *, versions=None, recorded_at=None):
    payload = record_input_payload(module, raw_payload)
    # These are the two record forms that inherit the routine name and note.
    if module not in ('sleep', 'medication') or member.can_manage or member.room.guest_sensitive:
        return payload, note
    if '_schedule' not in payload:
        return payload, note
    marker = payload['_schedule'] if isinstance(payload['_schedule'], dict) else {}
    snap = _version_for(member, marker, module, versions, recorded_at)
    allowed = set(services.visible_modules(member))
    if snap and all(isinstance(entry, dict) and entry.get('module') in allowed for entry in snap['items']):
        return payload, note
    title = payload.get('routine_title')
    if title and (not snap or title in (snap.get('name'), marker.get('name'))):
        payload = {**payload, 'routine_title': SHARED_TITLE}
    if note and (not snap or note == snap.get('note')):
        note = ''
    return payload, note


def shared_record(member, row, *, versions=None):
    """Return a read-only view without mutating a model subsequently used by a writer."""
    # Ledger queries use named tuples with only stock-event columns. They carry
    # no editable routine note and filter_rows already checked their visibility.
    if not isinstance(row, Activity):
        return row
    if row.module not in ('sleep', 'medication') or member.can_manage or member.room.guest_sensitive:
        # Projections used by reports may intentionally defer the note.
        if 'payload' not in row.__dict__:
            return row
        payload = record_input_payload(row.module, row.payload)
        if payload is row.payload:
            return row
        result = copy(row)
        result.payload = payload
        return result
    payload, note = shared_record_text(member, row.module, row.payload, row.note, versions=versions, recorded_at=row.created_at)
    if payload is row.payload and note == row.note:
        return row
    result = copy(row)
    result.payload, result.note = payload, note
    return result
