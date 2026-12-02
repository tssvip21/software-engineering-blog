"""Bind room-management writes to the existing forms and versioned commands."""
import uuid

from django import forms
from django.core.exceptions import ValidationError

from care import services
from care.services.profiles import apply_once

from .common import form_data, form_schema, invalid_form, ok


def posted(request, form_class=None, *, list_fields=()):
    if request.method != "POST":
        return None
    return form_data(request.api_data, fields=form_class.base_fields if form_class else None, list_fields=list_fields)


def token_field(form):
    form.fields.setdefault("request_token", forms.UUIDField(widget=forms.HiddenInput, initial=uuid.uuid4))
    form.fields["request_token"].required = True
    return form


def persist(request, member, form, operation, resource, command, *, create=False):
    token_field(form)
    if request.method != "POST":
        return ok({"form": form_schema(form)})
    try:
        result = apply_once(member, form, operation, command, resource=resource, manager_only=True)
    except ValidationError as exc:
        if not isinstance(exc, services.Conflict) and form.errors:
            return invalid_form(form)
        raise
    return ok(result, status=201 if create and not result.get("replayed") else 200)


def saved(obj):
    return {"id": str(obj.pk), "version": obj.version}
