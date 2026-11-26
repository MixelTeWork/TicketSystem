import base64
from typing import Literal, TypedDict

from bafser import (
    Constants,
    JsonObj,
    JsonOpt,
    PublicError,
    TJson,
    Undefined,
    doc_api,
    get_datetime_utc,
    get_json_values_from_req,
    jsonify_list,
    protected_route,
    response_not_found,
)
from flask import Blueprint, abort, current_app, jsonify

from data._operations import Operations
from data.event import Event
from data.font import Font
from data.img import Image
from data.ticket_category import TicketCatalogData, TicketCategory
from data.ticket_type import TicketType, TicketTypeData
from data.user import User
from utils import access_required_by_eventId
from utils.ticket_rendering import RenderError, TicketRenderData, TicketRenderResources, preview_ticket_png

bp = Blueprint("ticket_types", __name__)


class TicketDesignPreviewData(TypedDict):
    image: str | None
    warnings: list[str]


class CategoryIdRefJson(JsonObj):
    id: int = JsonObj.field(min_value=1, max_value=Constants.INT32_MAX)


class CategoryClientRefJson(JsonObj):
    clientId: str = JsonObj.field(min_length=1)


class CategoryAddJson(JsonObj):
    action: Literal["add"]
    clientId: str = JsonObj.field(min_length=1)
    name: str = JsonObj.field(min_length=1, max_length=64)


class CategoryUpdateJson(JsonObj):
    action: Literal["update"]
    id: int = JsonObj.field(min_value=1, max_value=Constants.INT32_MAX)
    name: str = JsonObj.field(min_length=1, max_length=64)


class CategoryDeleteJson(JsonObj):
    action: Literal["delete"]
    id: int = JsonObj.field(min_value=1, max_value=Constants.INT32_MAX)


class VariantAddJson(JsonObj):
    action: Literal["add"]
    categoryRef: CategoryIdRefJson | CategoryClientRefJson
    dayOffsets: list[int]
    name: str = JsonObj.field(min_length=1, max_length=64)
    price: int | None = JsonObj.field(default=None, min_value=0, max_value=Constants.INT32_MAX)
    quantity: int | None = JsonObj.field(default=None, min_value=0, max_value=Constants.INT32_MAX)
    onlineSaleEnabled: bool = JsonObj.field(default=False)


class VariantUpdateJson(JsonObj):
    action: Literal["update"]
    id: int = JsonObj.field(min_value=1, max_value=Constants.INT32_MAX)
    name: JsonOpt[str] = JsonObj.field(min_length=1, max_length=64)
    price: JsonOpt[int | None] = JsonObj.field(min_value=0, max_value=Constants.INT32_MAX)
    quantity: JsonOpt[int | None] = JsonObj.field(min_value=0, max_value=Constants.INT32_MAX)
    onlineSaleEnabled: JsonOpt[bool]


class VariantDeleteJson(JsonObj):
    action: Literal["delete"]
    id: int = JsonObj.field(min_value=1, max_value=Constants.INT32_MAX)


class CatalogChangesJson(JsonObj):
    categoryChanges: list[CategoryAddJson | CategoryUpdateJson | CategoryDeleteJson]
    typeChanges: list[VariantAddJson | VariantUpdateJson | VariantDeleteJson]


@bp.route("/api/events/<int:eventId>/ticket_types")
@doc_api(res=list[TicketTypeData], desc="Типы билетов события")
@protected_route(perms=Operations.page_events)
@access_required_by_eventId
def ticket_types(eventId: int):
    ttypes = TicketType.all_for_event(eventId)
    return jsonify_list(ttypes)


@bp.get("/api/events/<int:eventId>/ticket_categories")
@doc_api(res=TicketCatalogData, desc="Каталог категорий и состояний разновидностей")
@protected_route(perms=Operations.change_ticket_types)
@access_required_by_eventId
def ticket_categories(eventId: int):
    if Event.get(eventId) is None:
        return response_not_found("event", eventId)
    return jsonify(TicketCategory.catalog_for_event(eventId))


@bp.post("/api/events/<int:eventId>/ticket_types")
@doc_api(req=CatalogChangesJson, res=TicketCatalogData, desc="Изменить каталог билетов")
@protected_route(perms=Operations.change_ticket_types)
@access_required_by_eventId
def change_ticket_types(eventId: int):
    user = User.current
    data = CatalogChangesJson.get_from_req()

    event = Event.get(eventId, for_update=True)
    if event is None or event.deleted:
        return response_not_found("event", eventId)

    now = get_datetime_utc()
    clients: dict[str, TicketCategory] = {}

    def category_by_id(category_id: int) -> TicketCategory:
        category = TicketCategory.get(category_id, for_update=True)
        if category is None or category.eventId != event.id:
            raise PublicError("Category not found for this event")
        return category

    for change in data.categoryChanges:
        if isinstance(change, CategoryAddJson):
            if change.clientId in clients:
                raise PublicError("New category requires a unique clientId")
            clients[change.clientId] = TicketCategory.add(user, event, change.name, now)
        else:
            category = category_by_id(change.id)
            if isinstance(change, CategoryUpdateJson):
                category.update(user, change.name, commit=False, now=now)
            else:
                category.delete(user, commit=False, now=now)

    for change in data.typeChanges:
        if isinstance(change, VariantAddJson):
            ref = change.categoryRef
            if isinstance(ref, CategoryClientRefJson):
                category = clients.get(ref.clientId)
                if category is None or category.deleted:
                    raise PublicError("Unknown category clientId")
            else:
                category = category_by_id(ref.id)
            TicketType.add(
                user, event, change.name, change.price, now, category, change.dayOffsets, change.quantity, onlineSaleEnabled=change.onlineSaleEnabled
            )
        else:
            variant = TicketType.get(change.id, for_update=True)
            if variant is None:
                raise PublicError("TicketType not found for this event")
            if variant.eventId != event.id:
                raise PublicError("TicketType is for another event")
            variant.refresh_current_relations(event)
            if variant.category.deleted:
                raise PublicError("TicketType not found for this event")
            if isinstance(change, VariantUpdateJson):
                variant.update(
                    user,
                    variant.name if change.name is Undefined else change.name,
                    variant.price if change.price is Undefined else change.price,
                    quantity=change.quantity,
                    onlineSaleEnabled=change.onlineSaleEnabled,
                    commit=False,
                    now=now,
                )
            else:
                variant.delete(user, commit=False, now=now)
    user.db_sess.commit()
    return jsonify(TicketCategory.catalog_for_event(eventId))


@bp.route("/api/ticket_types/<int:typeId>")
@doc_api(res=TicketTypeData, desc="Получить тип билета")
@protected_route(perms=Operations.page_events)
def ticket_type(typeId: int):
    user = User.current
    ttype = TicketType.get(typeId)
    if ttype is None:
        return response_not_found("ticketType", typeId)

    if not user.has_access(ttype.eventId):
        abort(403)

    return ttype.get_dict()


@bp.post("/api/ticket_types/<int:typeId>")
@doc_api(req=TJson["img", dict | None, "pattern", dict], res=TicketTypeData, desc="Изменить оформление типа билета")
@protected_route(perms=Operations.change_ticket_types)
def change_ticket_type(typeId: int):
    user = User.current
    img_json, pattern = get_json_values_from_req(("img", dict | None, None), ("pattern", dict))

    ttype = TicketType.get(typeId)
    if ttype is None:
        return response_not_found("ticketType", typeId)
    if not user.has_access(ttype.eventId):
        abort(403)

    event = Event.get(ttype.eventId, for_update=True)
    ttype = TicketType.get(typeId, for_update=True)
    if event is None or ttype is None:
        return response_not_found("ticketType", typeId)
    ttype.refresh_current_relations(event)
    if ttype.category.deleted:
        return response_not_found("ticketType", typeId)

    img = None
    if img_json is not None:
        img = Image.new(user, img_json, commit=False)
    ttype.update_design(user, pattern, img)
    user.db_sess.commit()

    return ttype.get_dict()


@bp.get("/api/ticket_types/<int:typeId>/preview")
@doc_api(res=TicketDesignPreviewData, desc="Проверить сохранённое оформление на тестовом билете")
@protected_route(perms=Operations.change_ticket_types)
def ticket_type_preview(typeId: int):
    user = User.current
    ttype = TicketType.get(typeId)
    if ttype is None:
        return response_not_found("ticketType", typeId)
    if not user.has_access(ttype.eventId):
        abort(403)

    pattern = ttype.pattern
    font_ids: set[int] = set()
    if isinstance(pattern, dict) and isinstance(pattern.get("objects"), list):
        for obj in pattern["objects"][:64]:
            if isinstance(obj, dict) and type(obj.get("f")) is int and 0 <= obj["f"] <= 2_147_483_647:
                font_ids.add(obj["f"])
    fonts = Font.query().filter(Font.id.in_(font_ids)).all() if font_ids else []
    resources = TicketRenderResources(
        image_path=ttype.image.get_path() if ttype.image is not None and not ttype.image.deleted else None,
        pattern=pattern,
        font_paths={font.id: font.get_path() for font in fonts},
        allowed_roots=(current_app.config["IMAGES_FOLDER"], current_app.config["FONTS_FOLDER"]),
    )
    sample = TicketRenderData(
        ticket_id=1,
        code="000-000000-0-00-0000",
        person_name="Образец: Александра Константинопольская — Alexandra Example — 太阳",
        promocode="ПРИМЕР2026",
        price=ttype.price,
        event_name=ttype.event.name,
        type_name=ttype.name,
        valid_dates=tuple(ttype.valid_dates),
    )
    # Keep rendering outside the read transaction, including optional JWT locks.
    user.db_sess.rollback()
    try:
        rendered, messages = preview_ticket_png(sample, resources)
    except (RenderError, ImportError, MemoryError, OSError, ValueError):
        return {"image": None, "warnings": ["Не удалось построить образец. Проверьте фон, шрифты и размеры элементов."]}
    return {"image": "data:image/png;base64," + base64.b64encode(rendered.png).decode("ascii"), "warnings": messages}
