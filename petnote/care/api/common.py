"""Serialization and HTTP semantics shared by the versioned data endpoints."""
from functools import wraps

from django import forms
from django.core.exceptions import PermissionDenied, RequestDataTooBig, ValidationError
from django.db import InterfaceError, OperationalError
from django.http import Http404, JsonResponse, QueryDict

from care import services
from care.json_inputs import InvalidJSON, load_json


JSON_FORMAT = {"ensure_ascii": False, "separators": (",", ":")}


class ApiProblem(Exception):
    def __init__(self, status, code, message, fields=None):
        super().__init__(message)
        self.status, self.code, self.message, self.fields = status, code, message, fields


def ok(data, status=200):
    return JsonResponse({"api_version": 1, "data": data}, status=status, json_dumps_params=JSON_FORMAT)


def error(status, code, message, fields=None):
    detail = {"code": code, "message": message}
    if fields is not None:
        detail["fields"] = fields
    return JsonResponse({"api_version": 1, "error": detail}, status=status, json_dumps_params=JSON_FORMAT)


def invalid_form(form):
    return error(422, "validation_error", "입력한 값을 확인해 주세요.", form.errors.get_json_data())


def form_data(mapping, *, fields=None, list_fields=()):
    """Bind JSON to Django without silently selecting the last value or enabling an invalid checkbox."""
    data = QueryDict(mutable=True)
    for key, value in mapping.items():
        field = fields.get(key) if fields is not None else None
        allows_list = key in list_fields or getattr(getattr(field, "widget", None), "allow_multiple_selected", False)
        values = value if isinstance(value, list) else [value]
        if ((isinstance(value, list) and not allows_list)
                or any(isinstance(item, (dict, list)) for item in values)):
            raise ApiProblem(422, "validation_error", "입력값의 형식을 확인해 주세요.",
                             {key: [{"message": "이 항목에 맞는 값의 형식을 사용해 주세요.", "code": "invalid"}]})
        if isinstance(field, forms.BooleanField):
            if value in (None, "") or value is False or isinstance(value, str) and value.lower() in ("false", "off", "0"):
                values = ["false"]
            elif value is True or isinstance(value, str) and value.lower() in ("true", "on", "1"):
                values = ["true"]
            else:
                raise ApiProblem(422, "validation_error", "선택 여부를 확인해 주세요.",
                                 {key: [{"message": "true 또는 false를 보내 주세요.", "code": "invalid"}]})
        data.setlist(key, ["" if item is None else "true" if item is True else "false" if item is False
                           else str(item) for item in values])
    return data


def _kind(field):
    for cls, name in ((forms.MultipleChoiceField, "multiselect"), (forms.ModelMultipleChoiceField, "multiselect"),
                      (forms.ChoiceField, "select"), (forms.BooleanField, "boolean"),
                      (forms.DateTimeField, "datetime"), (forms.DateField, "date"), (forms.TimeField, "time"),
                      (forms.UUIDField, "uuid"), (forms.DecimalField, "decimal"), (forms.IntegerField, "integer")):
        if isinstance(field, cls):
            return name
    return "text"


def _choices(options):
    result = []
    for value, label in options:
        if isinstance(label, (list, tuple)):
            result.extend(_choices(label))
        else:
            result.append({"value": str(value), "label": str(label)})
    return result


def form_schema(form):
    """Use the same field choices, defaults, validation limits and disabled values as the saved form."""
    rows = []
    for name, field in form.fields.items():
        bound = form[name]
        row = {"name": name, "label": str(bound.label or name), "type": _kind(field),
               "required": field.required, "read_only": field.disabled, "hidden": field.widget.is_hidden,
               "help": str(field.help_text or ""), "initial": bound.value()}
        for attr in ("min_value", "max_value", "min_length", "max_length", "decimal_places"):
            v = getattr(field, attr, None)
            if v is not None:
                row[attr] = v
        if hasattr(field, "choices"):
            row["choices"] = _choices(field.choices)
        rows.append(row)
    return {"fields": rows}


def _decode(request):
    if request.content_type != "application/json":
        raise ApiProblem(415, "unsupported_media_type", "요청 본문을 application/json으로 보내 주세요.")
    try:
        payload = load_json(request.body)
    except InvalidJSON:
        raise ApiProblem(400, "invalid_json", "JSON 형식을 확인해 주세요.") from None
    if not isinstance(payload, dict):
        raise ApiProblem(400, "invalid_json", "요청 본문에 JSON 객체가 필요해요.")
    return payload


def _endpoint(methods, *, room_scoped):
    allowed = tuple(dict.fromkeys((*methods, "HEAD") if "GET" in methods else methods))

    def decorate(view):
        @wraps(view)
        def dispatch(request, *args, **kwargs):
            if request.method not in allowed:
                response = error(405, "method_not_allowed", "이 주소에서 사용할 수 없는 요청 방식이에요.")
                response.headers["Allow"] = ", ".join(allowed)
                return response
            try:
                if room_scoped:
                    if not request.user.is_authenticated and services.guest_identity(request) is None:
                        raise ApiProblem(401, "authentication_required", "로그인하거나 초대로 돌봄 공간에 참여해 주세요.")
                    _, member = services.get_room(request, kwargs.pop("room_id"), navigation=False)
                    args = (member, *args)
                if request.method not in ("GET", "HEAD"):
                    request.api_data = _decode(request)
                return view(request, *args, **kwargs)
            except ApiProblem as exc:
                return error(exc.status, exc.code, exc.message, exc.fields)
            except services.Conflict as exc:
                return error(409, "conflict", " ".join(exc.messages))
            except ValidationError as exc:
                return error(422, "validation_error", " ".join(exc.messages))
            except Http404:
                return error(404, "not_found", "요청한 자료를 찾을 수 없어요.")
            except PermissionDenied:
                return error(403, "permission_denied", "이 작업을 할 권한이 없어요.")
            except RequestDataTooBig:
                return error(413, "request_too_large", "요청한 자료가 너무 커요.")
            except (InterfaceError, OperationalError):
                return error(503, "temporarily_unavailable", "잠시 후 다시 시도해 주세요.")
        dispatch.api_methods = allowed
        return dispatch
    return decorate


def endpoint(*methods):
    return _endpoint(methods, room_scoped=False)


def room_endpoint(*methods):
    return _endpoint(methods, room_scoped=True)
