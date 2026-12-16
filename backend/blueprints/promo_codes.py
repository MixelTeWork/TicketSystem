from datetime import datetime

from bafser import Constants, JsonObj, doc_api, protected_route, response_not_found
from flask import Blueprint, jsonify

from data import Operations
from data.event import Event
from data.sales.promo import PromoCode, PromoCodeData, PromoKind
from data.user import User
from utils import access_required_by_eventId

bp = Blueprint("promo_codes", __name__)


def _parse_expiry(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("Expiry must be an ISO timestamp")
    # Python 3.10's fromisoformat accepts numeric offsets, but not the UTC Z suffix.
    return datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)


class CreatePromoCodeJson(JsonObj):
    __datetime_parser__ = staticmethod(_parse_expiry)

    code: str
    kind: PromoKind
    value: int = JsonObj.field(min_value=1, max_value=Constants.INT32_MAX)
    maxUses: int = JsonObj.field(min_value=0, max_value=Constants.INT32_MAX)
    expiresAt: datetime | None = None

    def _validate_object(self) -> str | None:
        if self.expiresAt is not None and (self.expiresAt.tzinfo is None or self.expiresAt.utcoffset() is None):
            return "Укажите часовой пояс срока действия промокода"
        return None


class UpdatePromoCodeJson(CreatePromoCodeJson):
    enabled: bool
    version: int = JsonObj.field(min_value=1, max_value=Constants.INT32_MAX)


@bp.get("/api/events/<int:eventId>/promo_codes")
@doc_api(res=list[PromoCodeData], desc="Промокоды мероприятия")
@protected_route(perms=Operations.get_promo_codes)
@access_required_by_eventId
def promo_codes(eventId: int):
    user = User.current
    event = Event.get(eventId, includeDeleted=True, for_update=True, db_sess=user.db_sess)
    if event is None:
        return response_not_found("event", eventId)
    promos = PromoCode.all_for_event(user, event)
    usage = PromoCode.usage_for_event(event, promos)
    result = [promo.get_dict(usage[promo.id]) for promo in promos]
    user.db_sess.commit()
    return jsonify(result)


@bp.post("/api/events/<int:eventId>/promo_codes")
@doc_api(req=CreatePromoCodeJson, res=PromoCodeData, desc="Добавить промокод")
@protected_route(perms=Operations.add_promo_code)
@access_required_by_eventId
def add_promo_code(eventId: int):
    user = User.current
    data = CreatePromoCodeJson.get_from_req()
    event = Event.get(eventId, includeDeleted=True, for_update=True, db_sess=user.db_sess)
    if event is None:
        return response_not_found("event", eventId)
    promo = PromoCode.add(user, event, data.code, data.kind, data.value, data.maxUses, data.expiresAt)
    result = promo.get_dict(promo.unused_counts())
    user.db_sess.commit()
    return jsonify(result)


@bp.post("/api/events/<int:eventId>/promo_codes/<int:promoId>")
@doc_api(req=UpdatePromoCodeJson, res=PromoCodeData, desc="Изменить промокод")
@protected_route(perms=Operations.change_promo_code)
@access_required_by_eventId
def change_promo_code(eventId: int, promoId: int):
    user = User.current
    data = UpdatePromoCodeJson.get_from_req()
    event = Event.get(eventId, includeDeleted=True, for_update=True, db_sess=user.db_sess)
    if event is None:
        return response_not_found("event", eventId)
    PromoCode._check_actor(user, event)
    promo = PromoCode.query(for_update=True, db_sess=user.db_sess).filter_by(id=promoId, eventId=event.id).first()
    if promo is None:
        return jsonify({"msg": "Промокод не найден"}), 404
    usage = promo.update(user, event, data.code, data.kind, data.value, data.maxUses, data.expiresAt, data.enabled, expected_version=data.version)
    result = promo.get_dict(usage)
    user.db_sess.commit()
    return jsonify(result)
