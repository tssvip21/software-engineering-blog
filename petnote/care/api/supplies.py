"""Supply catalogue, verified stock movements and reusable entry presets."""
from django.core.exceptions import ValidationError
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.urls import path, reverse

from care import services
from care.inventory import packaging
from care.inventory import supplies as inventory
from care.inventory.ledger import normalized_item
from care.modules import MODULES
from care.services.presets import (
    PRESET_MODULES,
    PresetForm,
    preset_input,
    save_preset,
    visible_presets,
)

from .common import ApiProblem, form_schema, invalid_form, ok, room_endpoint
from .management import persist, posted, saved, token_field
from .record_schema import page_number


def product_info(product):
    return {
        "id": str(product.pk), "version": product.version, "name": product.name, "brand": product.brand,
        "category": product.category, "active": product.active, "notes": product.notes,
        "package": packaging.info(product), "stock_item": product.stock_item, "stock_unit": product.stock_unit,
        "nutrition": services.product_snapshot(product) if product.category in inventory.FOOD else None,
    }


def supply_form(request, member, instance=None):
    category = request.GET.get("category", "meal")
    initial = {"category": category} if not instance and category in dict(inventory.CATEGORIES) else {}
    return inventory.SupplyForm(posted(request, inventory.SupplyForm), member=member, instance=instance, initial=initial)


def write_supply(member, form, product=None):
    try:
        result = inventory.save_supply(member, form, product)
    except ValidationError as exc:
        if not isinstance(exc, services.Conflict) and form.errors:
            return invalid_form(form)
        raise
    return ok(result, status=201 if not product and not result.get("replayed") else 200)


@room_endpoint("GET", "POST")
def supplies(request, member):
    if request.method == "POST":
        services.require_manager(member)
        return write_supply(member, supply_form(request, member))
    catalogue = inventory.visible_products(member).order_by("-active", "category", "name", "id")
    query = request.GET.get("q", "").strip()
    if len(query) > 100:
        raise ApiProblem(400, "invalid_query", "물품 검색어는 100자까지 입력해 주세요.")
    page = page_number(request.GET.get("page", 1), maximum=1_000_000)
    limit = page_number(request.GET.get("limit", 50), maximum=100)
    if query:
        catalogue = catalogue.filter(name__icontains=query)
    offset = (page - 1) * limit
    matches = list(catalogue[offset:offset + limit + 1])
    products = matches[:limit]
    enabled = {setting.key for setting in services.read_module_settings(member.room) if setting.enabled}
    allowed = set(services.visible_modules(member))
    enabled &= allowed
    balances = inventory.catalogue_balances(member, products) if "inventory" in allowed else {}
    rows = []
    for product in products:
        row = product_info(product)
        stock = balances.get((normalized_item(product.stock_item), product.stock_unit))
        module = inventory.RECORD_MODULE.get(product.category)
        row.update(record_module=module, can_record=product.active and module in enabled,
                   can_record_stock=bool(product.stock_item and "inventory" in enabled))
        row["stock"] = stock_balance(stock) if stock else None
        row["stock_context"] = packaging.stock_context(product, stock)
        rows.append(row)
    return ok({"items": rows, "can_manage": member.can_manage, "page": page,
               "next_page": page + 1 if len(matches) > limit else None})


@room_endpoint("GET")
def supply_new(request, member):
    services.require_manager(member)
    return ok({"form": form_schema(supply_form(request, member)),
               "stock_names_url": reverse("api_v1:stock-names", args=[member.room_id])})


@room_endpoint("GET", "POST")
def supply_detail(request, member, product_id):
    product = get_object_or_404(inventory.visible_products(member), pk=product_id)
    if request.method == "POST":
        services.require_manager(member)
        return write_supply(member, supply_form(request, member, product), product)
    result = {"item": product_info(product)}
    if member.can_manage:
        result["form"] = form_schema(supply_form(request, member, product))
        result["stock_names_url"] = reverse("api_v1:stock-names", args=[member.room_id])
    return ok(result)


@room_endpoint("GET")
def stock_names(request, member):
    services.require_manager(member)
    search = request.GET.get("q", "").strip()
    if len(search) > 100:
        raise ApiProblem(400, "invalid_query", "재고 검색어는 100자까지 입력해 주세요.")
    page = page_number(request.GET.get("page", 1), maximum=1_000_000)
    limit = page_number(request.GET.get("limit", 50), maximum=100)
    start = (page - 1) * limit
    items = list(inventory.stock_names(member, search)[start:start + limit + 1])
    return ok({"items": items[:limit], "page": page, "next_page": page + 1 if len(items) > limit else None})


def stock_balance(item):
    return {key: item[key] for key in
            ("id", "name", "unit", "balance", "minimum", "low", "complete", "negative", "estimated")}


@room_endpoint("GET")
def stock(request, member):
    services.require_module(member, "inventory")
    ledger = inventory.stock_view(member)
    items = []
    for item in ledger["items"]:
        view = stock_balance(item)
        view["display"] = {"value": item["display_value"], "unit": item["display_unit"]}
        view["context"] = item["context"]
        view["recent_events"] = [
            {key: event[key] for key in ("id", "module", "date", "movement", "amount", "unit", "unknown",
                                         "automatic", "before", "after", "package_text")}
            for event in item["recent_events"]
        ]
        items.append(view)
    return ok({"items": items, "issues": ledger["issues"]})


def preset_info(obj):
    return {**saved(obj), "title": obj.title, "module": obj.module, "active": obj.active,
            "is_default": obj.is_default, "product_id": obj.product_id, "values": preset_input(obj)}


def check_preset_module(member, module):
    services.require_module(member, module)
    if module not in PRESET_MODULES:
        raise Http404()


@room_endpoint("GET")
def preset_modules(request, member):
    return ok({"modules": [{"key": key, "name": MODULES[key].name} for key in services.visible_modules(member)
                           if key in PRESET_MODULES]})


@room_endpoint("GET", "POST")
def presets(request, member, module, preset_id=None):
    check_preset_module(member, module)
    query = visible_presets(member).filter(module=module)
    if not preset_id and request.method != "POST":
        return ok({"items": [preset_info(obj) for obj in query], "can_manage": member.can_manage})
    obj = get_object_or_404(query, pk=preset_id) if preset_id else None
    if request.method != "POST":
        result = {"item": preset_info(obj)}
        if member.can_manage:
            result["form"] = form_schema(token_field(PresetForm(member=member, module=module, instance=obj)))
        return ok(result)
    services.require_manager(member)
    form = PresetForm(posted(request, PresetForm), member=member, module=module, instance=obj)
    return persist(request, member, form, "api.preset.save", str(preset_id or "new:"+module),
                   lambda actor: saved(save_preset(actor, module, form, obj, _receipt=True)), create=obj is None)


@room_endpoint("GET")
def preset_new(request, member, module):
    services.require_manager(member)
    check_preset_module(member, module)
    return ok({"form": form_schema(token_field(PresetForm(member=member, module=module)))})


base = "rooms/<uuid:room_id>/"
urlpatterns = [
    path(base+"supplies/", supplies, name="supplies"),
    path(base+"supplies/form/", supply_new, name="supply-form"),
    path(base+"supplies/stock/", stock, name="stock"),
    path(base+"supplies/stock-names/", stock_names, name="stock-names"),
    path(base+"supplies/<uuid:product_id>/", supply_detail, name="supply-detail"),
    path(base+"presets/", preset_modules, name="preset-modules"),
    path(base+"presets/<slug:module>/", presets, name="presets"),
    path(base+"presets/<slug:module>/form/", preset_new, name="preset-form"),
    path(base+"presets/<slug:module>/<uuid:preset_id>/", presets, name="preset-detail"),
]
