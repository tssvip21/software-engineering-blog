"""Shared search, category counts, and deterministic previews for record readers."""
from datetime import timedelta
from itertools import islice

from django.db.models import Case, CharField, Count, F, Q, Subquery, Value, When, Window
from django.db.models.functions import RowNumber
from django.utils import timezone

from care.models import Activity
from care.modules import MODULES
from care.record_fields import JSONTextValue
from care.services.organization import CATEGORIES, MODULE_CATEGORIES
from care.services.record_visibility import SHARED_TITLE, prepare_routine_versions, shared_record_text


def search_records(member, query, term, modules):
    if not term:
        return query
    # Scope each searchable key to the module that defines it. A legacy payload
    # can contain a same-named key which that record's editor never displays.
    predicate = Q(note__icontains=term)
    by_key = {}
    for module in modules:
        keys = {field.key for field in MODULES[module].fields if field.kind == 'text'}
        if module in ('medication', 'sleep'):
            keys.add('routine_title')
        for key in keys:
            by_key.setdefault(key, []).append(module)
    aliases = {'search_' + key: JSONTextValue('payload', key) for key in by_key}
    for key, keys_modules in by_key.items():
        predicate |= Q(module__in=keys_modules, **{'search_' + key + '__icontains': term})
    restricted_sleep = 'sleep' in modules and not member.can_manage and not member.room.guest_sensitive
    match_shared_title = restricted_sleep and term.casefold() in SHARED_TITLE.casefold()
    scheduled = Q(module='sleep', payload__has_key='_schedule')
    if match_shared_title:
        predicate |= scheduled & Q(payload__has_key='routine_title')
    candidates = query.alias(**aliases).filter(predicate)
    if not restricted_sleep:
        return candidates
    # A public sleep record may have inherited a private mixed routine's defaults.
    # Restrict the second pass to matching scheduled records, leaving normal lists indexed.
    hidden = []
    needle = term.casefold()
    sleep_keys = [key for key, keys_modules in by_key.items() if 'sleep' in keys_modules]
    matches = candidates.filter(scheduled).order_by().values_list('pk', 'payload', 'note', 'created_at')
    iterator = matches.iterator(chunk_size=200)
    while batch := list(islice(iterator, 200)):
        versions = prepare_routine_versions(member, (('sleep', payload) for _, payload, _, _ in batch))
        for ident, payload, note, created_at in batch:
            shown, text = shared_record_text(member, 'sleep', payload, note, versions=versions, recorded_at=created_at)
            if not match_shared_title and text == note and shown is payload:
                continue
            values = [text, *(shown.get(key) for key in sleep_keys)]
            if not any(isinstance(value, str) and needle in value.casefold() for value in values):
                hidden.append(ident)
    return candidates.exclude(pk__in=hidden) if hidden else candidates


def category_counts(query, allowed, *, category=None):
    categories = MODULE_CATEGORIES if category in MODULE_CATEGORIES else CATEGORIES
    counts = dict(query.order_by().values_list('module').annotate(n=Count('id')))
    return [
        {'key': key, 'label': label, 'count': sum(counts.get(module, 0) for module in modules if module in allowed),
         'modules': [{'key': module, 'label': MODULES[module].name, 'count': counts.get(module, 0)}
                     for module in modules if module in allowed]}
        for key, (label, modules) in categories.items()
    ]


def category_previews(query, categories):
    """Use a bounded recent batch when it covers all requested categories."""
    populated = [entry for entry in categories if entry["count"] and entry["modules"]]
    if not populated:
        return {}
    order = ("-occurred_at", "-created_at", "-id")
    category_of = {item["key"]: entry["key"] for entry in populated for item in entry["modules"]}
    previews = {}
    sample_size = 3 * len(populated) * 2
    recent_query = query
    limit_by_date = sum(entry["count"] for entry in populated) > sample_size
    # Constrain the indexed time range before sorting a long-lived room.
    # If any category is missing its top three, rank the unrestricted query below.
    if limit_by_date:
        recent_query = query.filter(occurred_at__gte=timezone.now() - timedelta(days=7))
    latest_ids = recent_query.order_by(*order).values("pk")[:sample_size]
    recent = list(Activity.objects.filter(pk__in=Subquery(latest_ids)).select_related(
        "author", "performer").order_by(*order))
    for row in recent:
        key = category_of.get(row.module)
        if key is not None:
            rows = previews.setdefault(key, [])
            if len(rows) < 3:
                row.browse_category = key
                rows.append(row)
    if not limit_by_date and len(recent) < sample_size:
        return previews
    # Counts precede optional module filters, so they are upper bounds for
    # the supplied query. A category with only one or two matches is complete too.
    if all(len(previews.get(entry["key"], ())) == min(3, entry["count"]) for entry in populated):
        return previews

    # A rare category can be far back in time. For that case, use the complete
    # filtered result in one statement, including categories seen above.
    category = Case(*[
        When(module__in=[item["key"] for item in entry["modules"]], then=Value(entry["key"]))
        for entry in populated
    ], output_field=CharField())
    # Rank narrow identifiers before fetching payloads and related authors.
    # The supplied queryset keeps its access, search and date filters in both
    # stages, and each category retains the same deterministic three records.
    selected = (
        query.order_by().annotate(browse_category=category)
        .annotate(browse_position=Window(
            expression=RowNumber(), partition_by=[F("browse_category")],
            order_by=[F("occurred_at").desc(), F("created_at").desc(), F("id").desc()],
        ))
        .filter(browse_position__lte=3).values("pk")
    )
    rows = (query.filter(pk__in=Subquery(selected)).annotate(browse_category=category)
            .order_by("-occurred_at", "-created_at", "-id"))
    previews = {}
    for activity in rows:
        previews.setdefault(activity.browse_category, []).append(activity)
    return previews
