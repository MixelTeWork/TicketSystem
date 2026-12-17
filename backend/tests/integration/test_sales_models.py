from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest
from factories import single_day_variant

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from sqlalchemy.orm import Session

    from data.event import Event
    from data.sales.order import Order
    from data.sales.order import OrderItem
    from data.sales.payment import PaymentAttempt
    from data.sales.promo import PromoCode
    from data.sales.sale import Sale
    from data.ticket_type import TicketType
    from data.user import User


NOW = datetime(2026, 11, 19, 12)
EXPIRY = NOW + timedelta(days=7)


@contextmanager
def _expect_constraint_rejection() -> Iterator[None]:
    from sqlalchemy.exc import IntegrityError, OperationalError

    try:
        yield
    except IntegrityError:
        return
    except OperationalError as error:
        # PyMySQL classifies MySQL CHECK violations as OperationalError.
        if not error.orig.args or error.orig.args[0] != 3819:
            raise
    else:
        pytest.fail("Database accepted an invalid financial record")


@dataclass(frozen=True)
class SalesCatalog:
    event: Event
    variant: TicketType
    seller: User


@pytest.fixture
def sales_catalog(db_session: Session, admin: User, user_factory: Callable[..., User]) -> SalesCatalog:
    from data import Roles
    from data.event import Event

    seller = user_factory("sale-owner", "Seller", Roles.owner)
    event = Event.new(admin, "Financial models", date(2026, 11, 20))
    Event.get(event.id, for_update=True, db_sess=db_session)
    variant = single_day_variant(admin, event, "Admission", 100, NOW)
    db_session.commit()
    return SalesCatalog(event, variant, seller)


def test_sales_management_uses_existing_event_and_keeps_keys_stable(app, sales_catalog: SalesCatalog):
    from bafser import PublicError
    from services.sales.admin import configure_sale, list_sales

    event_id = sales_catalog.event.id
    seller_id = sales_catalog.seller.id
    with app.app_context():
        with pytest.raises(PublicError):
            configure_sale(event_id, seller_id, "close")
        assert not list_sales()
        sale = configure_sale(event_id, seller_id, "configure")
        assert not sale["enabled"]
        assert configure_sale(event_id, seller_id, "open") == {**sale, "enabled": True}
        assert configure_sale(event_id, seller_id, "configure") == {**sale, "enabled": True}
        assert len(list_sales()) == 1
        assert configure_sale(event_id, seller_id, "close") == sale


def test_manage_connects_opens_and_pauses_a_sale_in_one_session(app, sales_catalog: SalesCatalog, monkeypatch, capsys):
    from types import SimpleNamespace

    from scripts import sales_console
    from services.sales.admin import list_sales
    from services.sales.config import SalesConfig

    event_id = sales_catalog.event.id
    seller_id = sales_catalog.seller.id
    monkeypatch.setitem(app.config, "SALES_CONFIG", SalesConfig(seller_id=seller_id))
    monkeypatch.setattr(sales_console.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(sales_console, "run_worker", lambda: SimpleNamespace(busy=True))
    answers = iter(("П", "нет", f"#{event_id}", "1", "нет", "1", "да", "О", "1", "да", "+", "да", "1", "да", "", "", ""))
    prompts = []
    monkeypatch.setattr("builtins.input", lambda prompt: prompts.append(prompt) or next(answers))
    with app.app_context():
        assert sales_console.manage_order(None, stage=True) == 0
        sale, = list_sales()
    assert sale["sellerId"] == seller_id and sale["eventId"] == event_id and not sale["enabled"]
    text = capsys.readouterr().out
    assert "Введите номер мероприятия" in text and "Действие отменено" in text
    assert "Financial models" in text and "Seller" in text and f"saleKey = {sale['saleKey']}" in text
    assert "переключатель включён" in text and "TICKETSYSTEM_SALES_ENABLED=1" in text
    for label in ("Подключить продажу", "Открыть продажу", "Приостановить продажу"):
        assert any(
            "[ТЕСТ]" in prompt and label in prompt and f"#{event_id}" in prompt and f"организатор #{seller_id}" in prompt
            for prompt in prompts
        )


def test_sale_confirmation_rejects_changes_and_allows_shutdown_for_other_config(app, sales_catalog: SalesCatalog, monkeypatch):
    from bafser import PublicError
    from scripts.sales_console import _sale_action
    from services.sales.admin import configure_sale, list_sales
    from services.sales.config import SalesConfig

    event_id = sales_catalog.event.id
    seller_id = sales_catalog.seller.id
    missing = SalesConfig()
    with app.app_context():
        monkeypatch.setitem(app.config, "SALES_CONFIG", missing)
        event, = list_sales(include_unconfigured=True)
        assert _sale_action(event, missing) is None
        configure_sale(event_id, seller_id, "open")
        previous, = list_sales()
        assert _sale_action(previous, missing) == ("close", "Приостановить продажу")
        configure_sale(event_id, seller_id, "close", expected=previous)
        closed, = list_sales()
        assert _sale_action(closed, SalesConfig(seller_id=seller_id + 1)) is None
        with pytest.raises(PublicError, match="изменились"):
            configure_sale(event_id, seller_id, "close", expected=previous)
        assert not list_sales()[0]["enabled"]


def test_sale_can_be_stopped_after_seller_or_event_is_archived(app, db_session: Session, sales_catalog: SalesCatalog):
    from bafser import PublicError
    from services.sales.admin import configure_sale, list_sellers

    event_id = sales_catalog.event.id
    seller_id = sales_catalog.seller.id
    with app.app_context():
        assert (seller_id, "Seller") in list_sellers()
        sale = configure_sale(event_id, seller_id, "open")
        assert sale["enabled"]
        sales_catalog.seller.deleted = True
        db_session.commit()
        assert (seller_id, "Seller") not in list_sellers()
        with pytest.raises(PublicError):
            configure_sale(event_id, seller_id, "open")
        sales_catalog.event.deleted = True
        db_session.commit()
        assert configure_sale(event_id, seller_id, "close") == {**sale, "enabled": False}


@pytest.fixture
def sale(db_session: Session, admin: User, sales_catalog: SalesCatalog) -> Sale:
    from data.event import Event
    from data.sales.sale import Sale

    Event.get(sales_catalog.event.id, for_update=True, db_sess=db_session)
    sale = Sale.configure(admin, sales_catalog.event, sales_catalog.seller)
    db_session.commit()
    return sale


@pytest.fixture
def promo(db_session: Session, admin: User, sales_catalog: SalesCatalog) -> PromoCode:
    from data.event import Event
    from data.sales.promo import PromoCode

    Event.get(sales_catalog.event.id, for_update=True, db_sess=db_session)
    promo = PromoCode.add(admin, sales_catalog.event, "ORIGINAL", "percent", 20, 8, EXPIRY)
    db_session.commit()
    return promo


def _order_values(sale: Sale, **changes: Any) -> dict[str, Any]:
    return {
        "saleId": sale.id,
        "publicRef": str(uuid4()),
        "requestId": str(uuid4()),
        "requestHash": "1" * 64,
        "accessTokenHash": b"2" * 32,
        "buyerEmail": "buyer@example.test",
        "total": 100,
        "createdAt": NOW,
        "expiresAt": NOW + timedelta(minutes=20),
        "accessExpiresAt": NOW + timedelta(days=1),
        **changes,
    }


def _item_values(order: Order, catalog: SalesCatalog, promo: PromoCode | None = None, **changes: Any) -> dict[str, Any]:
    return {
        "orderId": order.id,
        "position": 1,
        "clientItemId": "visitor-1",
        "typeId": catalog.variant.id,
        "typeName": catalog.variant.name,
        "eventDate": catalog.event.date,
        "dayOffsets": [0],
        "personName": "Original visitor",
        "personLink": "original",
        "basePrice": 100,
        "discountAmount": 20 if promo is not None else 0,
        "finalPrice": 80 if promo is not None else 100,
        "promoCodeId": promo.id if promo is not None else None,
        "promoCode": promo.code if promo is not None else None,
        "promoKind": promo.kind if promo is not None else None,
        "promoValue": promo.value if promo is not None else None,
        "promoVersion": promo.version if promo is not None else None,
        **changes,
    }


def _payment_values(order: Order, **changes: Any) -> dict[str, Any]:
    return {
        "orderId": order.id,
        "number": 1,
        "merchantOrderId": uuid4().hex,
        "startRequestId": str(uuid4()),
        "gatewayFingerprint": b"g" * 32,
        "expectedAmountKopecks": order.total * 100,
        "createdAt": NOW,
        **changes,
    }


@pytest.fixture
def financial_records(
    db_session: Session, sale: Sale, sales_catalog: SalesCatalog
) -> tuple[Order, OrderItem, PaymentAttempt]:
    from data.sales.order import Order
    from data.sales.order import OrderItem
    from data.sales.payment import PaymentAttempt

    order = Order(**_order_values(sale))
    db_session.add(order)
    db_session.flush()
    item = OrderItem(**_item_values(order, sales_catalog))
    attempt = PaymentAttempt(**_payment_values(order))
    db_session.add_all([item, attempt])
    db_session.commit()
    return order, item, attempt


def test_sale_configuration_defaults_and_audit_follow_outer_rollback(
    db_session: Session, admin: User, sales_catalog: SalesCatalog
):
    from bafser import Log

    from data.event import Event
    from data.sales.sale import Sale

    before_logs = db_session.query(Log).count()
    Event.get(sales_catalog.event.id, for_update=True, db_sess=db_session)
    configured = Sale.configure(admin, sales_catalog.event, sales_catalog.seller)
    db_session.flush()
    configured_id = configured.id
    assert configured.enabled is False
    assert sales_catalog.variant.onlineSaleEnabled is False
    assert configured.catalogVersion == 1
    assert configured.publishedVersion == 0
    assert configured.sellerId == sales_catalog.seller.id
    assert Sale.configure(admin, sales_catalog.event, sales_catalog.seller) is configured
    assert db_session.query(Log).filter_by(tableName="Sale", recordId=configured_id, actionCode="added").count() == 1

    db_session.rollback()

    assert Sale.get(configured_id, db_sess=db_session) is None
    assert db_session.query(Log).count() == before_logs


@pytest.mark.parametrize("rejected", ["manager_actor", "owner_actor", "deleted_admin_actor", "admin_seller", "deleted_seller"])
def test_sale_configuration_requires_admin_and_live_owner_seller(
    db_session: Session, admin: User, sales_catalog: SalesCatalog, user_factory: Callable[..., User], rejected: str
):
    from bafser import PublicError

    from data import Roles
    from data.event import Event
    from data.sales.sale import Sale

    actor = admin
    seller = sales_catalog.seller
    if rejected in ("manager_actor", "owner_actor"):
        role = Roles.manager if rejected == "manager_actor" else Roles.owner
        actor = user_factory("sale-actor", "Actor", role)
        actor.add_access(sales_catalog.event.id, admin)
    elif rejected == "deleted_admin_actor":
        actor.deleted = True
        db_session.commit()
        assert actor.is_admin()
    elif rejected == "admin_seller":
        seller = admin
    else:
        seller.deleted = True
        db_session.commit()
    Event.get(sales_catalog.event.id, for_update=True, db_sess=db_session)

    with pytest.raises(PublicError) as error:
        Sale.configure(actor, sales_catalog.event, seller)
    if rejected.endswith("actor"):
        assert error.value.status == 403
    assert db_session.query(Sale).count() == 0


def test_sale_configuration_requires_current_event_lock(db_session: Session, admin: User, sales_catalog: SalesCatalog):
    from bafser import ForUpdateRequiredError

    from data.sales.sale import Sale

    with pytest.raises(ForUpdateRequiredError):
        Sale.configure(admin, sales_catalog.event, sales_catalog.seller)
    assert db_session.query(Sale).count() == 0


@pytest.mark.parametrize("participant", ["actor", "seller"])
def test_sale_configuration_rejects_foreign_sessions(
    db_session: Session, admin: User, sales_catalog: SalesCatalog, participant: str
):
    from sqlalchemy.orm import Session

    from data.event import Event
    from data.sales.sale import Sale
    from data.user import User

    Event.get(sales_catalog.event.id, for_update=True, db_sess=db_session)
    with Session(bind=db_session.get_bind()) as foreign_session:
        actor = User.get(admin.id, db_sess=foreign_session) if participant == "actor" else admin
        seller = User.get(sales_catalog.seller.id, db_sess=foreign_session) if participant == "seller" else sales_catalog.seller
        with pytest.raises(ValueError):
            Sale.configure(actor, sales_catalog.event, seller)
    assert db_session.query(Sale).count() == 0


def test_configured_sale_cannot_change_seller(
    db_session: Session, admin: User, sales_catalog: SalesCatalog, sale: Sale, user_factory: Callable[..., User]
):
    from bafser import PublicError

    from data import Roles
    from data.event import Event
    from data.sales.sale import Sale

    other_seller = user_factory("other-owner", "Other seller", Roles.owner)
    Event.get(sales_catalog.event.id, for_update=True, db_sess=db_session)
    with pytest.raises(PublicError) as error:
        Sale.configure(admin, sales_catalog.event, other_seller)
    assert error.value.status == 409
    assert sale.sellerId == sales_catalog.seller.id
    assert db_session.query(Sale).count() == 1


@pytest.mark.parametrize(
    "role_name,grant_access,allowed",
    [("manager", True, True), ("manager", False, False), ("owner", True, False), ("clerk", True, False), ("usher", True, False)],
)
def test_promo_management_requires_manager_and_event_access(
    db_session: Session, admin: User, sales_catalog: SalesCatalog, user_factory: Callable[..., User],
    promo: PromoCode, role_name: str, grant_access: bool, allowed: bool,
):
    from bafser import PublicError

    from data import Roles
    from data.event import Event
    from data.sales.promo import PromoCode

    actor = user_factory("promo-actor", "Promo actor", getattr(Roles, role_name))
    if grant_access:
        actor.add_access(sales_catalog.event.id, admin)
    Event.get(sales_catalog.event.id, for_update=True, db_sess=db_session)
    if allowed:
        created = PromoCode.add(actor, sales_catalog.event, "MANAGER", "fixed", 10, 2, EXPIRY)
        db_session.commit()
        Event.get(sales_catalog.event.id, for_update=True, db_sess=db_session)
        PromoCode.get(created.id, for_update=True, db_sess=db_session)
        created.update(actor, sales_catalog.event, "MANAGER", "fixed", 15, 2, EXPIRY, True, expected_version=created.version)
        db_session.flush()
        assert created.value == 15
        assert created.version == 2
    else:
        with pytest.raises(PublicError) as error:
            PromoCode.add(actor, sales_catalog.event, "FORBIDDEN", "fixed", 10, 2, EXPIRY)
        assert error.value.status == 403
        PromoCode.get(promo.id, for_update=True, db_sess=db_session)
        with pytest.raises(PublicError) as error:
            promo.update(actor, sales_catalog.event, "FORBIDDEN", "fixed", 10, 8, EXPIRY, False, expected_version=promo.version)
        assert error.value.status == 403
        assert (promo.code, promo.value, promo.version, promo.enabled) == ("ORIGINAL", 20, 1, True)
        assert db_session.query(PromoCode).count() == 1


@pytest.mark.parametrize("operation", ["add", "update", "usage"])
def test_promo_commands_require_current_event_lock(
    db_session: Session, admin: User, sales_catalog: SalesCatalog, promo: PromoCode, operation: str
):
    from bafser import ForUpdateRequiredError

    from data.sales.promo import PromoCode

    with pytest.raises(ForUpdateRequiredError):
        if operation == "add":
            PromoCode.add(admin, sales_catalog.event, "NEW", "fixed", 10, 2, EXPIRY)
        elif operation == "update":
            promo.update(admin, sales_catalog.event, "NEW", "fixed", 10, 2, EXPIRY, True, expected_version=promo.version)
        else:
            promo.usage(sales_catalog.event)
    assert promo.code == "ORIGINAL"


def test_promo_update_requires_its_own_lock(db_session: Session, admin: User, sales_catalog: SalesCatalog, promo: PromoCode):
    from bafser import ForUpdateRequiredError

    from data.event import Event

    Event.get(sales_catalog.event.id, for_update=True, db_sess=db_session)
    with pytest.raises(ForUpdateRequiredError):
        promo.update(admin, sales_catalog.event, "NEW", "fixed", 10, 2, EXPIRY, True, expected_version=promo.version)
    assert promo.version == 1


def test_promo_usage_requires_its_own_current_lock(db_session: Session, sales_catalog: SalesCatalog, promo: PromoCode):
    from bafser import ForUpdateRequiredError

    from data.event import Event
    from data.sales.promo import PromoCode

    Event.get(sales_catalog.event.id, for_update=True, db_sess=db_session)
    with pytest.raises(ForUpdateRequiredError):
        promo.usage(sales_catalog.event)
    PromoCode.get(promo.id, for_update=True, db_sess=db_session)
    assert promo.usage(sales_catalog.event) == {"paid": 0, "held": 0, "remaining": 8}


@pytest.mark.parametrize("foreign_record", ["actor", "promo"])
def test_promo_commands_reject_foreign_sessions(
    db_session: Session, admin: User, sales_catalog: SalesCatalog, promo: PromoCode, foreign_record: str
):
    from sqlalchemy.orm import Session

    from data.event import Event
    from data.sales.promo import PromoCode
    from data.user import User

    Event.get(sales_catalog.event.id, for_update=True, db_sess=db_session)
    with Session(bind=db_session.get_bind()) as foreign_session:
        if foreign_record == "actor":
            foreign_actor = User.get(admin.id, db_sess=foreign_session)
            with pytest.raises(ValueError):
                PromoCode.add(foreign_actor, sales_catalog.event, "FOREIGN", "fixed", 10, 2, EXPIRY)
        else:
            foreign_promo = PromoCode.get(promo.id, db_sess=foreign_session)
            with pytest.raises(ValueError):
                foreign_promo.usage(sales_catalog.event)
    assert db_session.query(PromoCode).count() == 1


def test_promo_cannot_be_used_or_edited_under_another_event_lock(db_session: Session, admin: User, promo: PromoCode):
    from data.event import Event
    from data.sales.promo import PromoCode

    other_event = Event.new(admin, "Wrong promo event", date(2026, 11, 21))
    Event.get(other_event.id, for_update=True, db_sess=db_session)
    PromoCode.get(promo.id, for_update=True, db_sess=db_session)
    with pytest.raises(ValueError):
        promo.usage(other_event)
    with pytest.raises(ValueError):
        promo.update(admin, other_event, "WRONG-EVENT", "fixed", 10, 8, EXPIRY, True, expected_version=promo.version)
    assert (promo.code, promo.version) == ("ORIGINAL", 1)


def test_promo_normalization_preserves_unicode_and_script_distinctions(
    db_session: Session, admin: User, sales_catalog: SalesCatalog
):
    from bafser import PublicError

    from data.event import Event
    from data.sales.promo import PromoCode, PromoCodeAlias, normalize_promo_code

    Event.get(sales_catalog.event.id, for_update=True, db_sess=db_session)
    canonical = PromoCode.add(admin, sales_catalog.event, " \tЕ\u0308лКа-2026_\n", "percent", 20, 8, EXPIRY)
    assert canonical.code == "ЁлКа-2026_"
    assert canonical.normalizedCode == "ёлка-2026_"
    assert len(canonical.codeHash) == 32
    assert canonical.codeHash == normalize_promo_code("ёЛКА-2026_")[2]
    distinct = [
        PromoCode.add(admin, sales_catalog.event, code, "fixed", 10, 8, EXPIRY)
        for code in ("ЕЛКА-2026_", "A")
    ]
    db_session.commit()
    assert len({canonical.codeHash, *(item.codeHash for item in distinct), normalize_promo_code("А")[2]}) == 4
    for collision in (" ёЛКА-2026_ ", "А"):
        Event.get(sales_catalog.event.id, for_update=True, db_sess=db_session)
        with pytest.raises(PublicError) as error:
            PromoCode.add(admin, sales_catalog.event, collision, "fixed", 10, 8, EXPIRY)
        assert error.value.code == "promo_code_exists"
        db_session.rollback()
    assert db_session.query(PromoCodeAlias).count() == 3


@pytest.mark.parametrize("code", ["", "two words", "a/b", "é", "x" * 65])
def test_invalid_promo_codes_leave_no_claims(db_session: Session, admin: User, sales_catalog: SalesCatalog, code: str):
    from bafser import PublicError

    from data.event import Event
    from data.sales.promo import PromoCode, PromoCodeAlias

    Event.get(sales_catalog.event.id, for_update=True, db_sess=db_session)
    with pytest.raises(PublicError):
        PromoCode.add(admin, sales_catalog.event, code, "fixed", 10, 8, EXPIRY)
    assert db_session.query(PromoCode).count() == 0
    assert db_session.query(PromoCodeAlias).count() == 0


def test_promo_old_alias_blocks_reuse_without_remaining_a_current_code(
    db_session: Session, admin: User, sales_catalog: SalesCatalog, promo: PromoCode
):
    from bafser import PublicError

    from data.event import Event
    from data.sales.promo import PromoCode, PromoCodeAlias, normalize_promo_code

    original_hash = promo.codeHash
    Event.get(sales_catalog.event.id, for_update=True, db_sess=db_session)
    PromoCode.get(promo.id, for_update=True, db_sess=db_session)
    promo.update(admin, sales_catalog.event, "RENAMED", "percent", 20, 8, EXPIRY, True, expected_version=promo.version)
    db_session.commit()
    assert PromoCode.find_current(promo.eventId, " original ", db_sess=db_session) is None
    assert db_session.query(PromoCodeAlias).filter_by(eventId=promo.eventId, codeHash=original_hash).one().promoCodeId == promo.id
    assert promo.codeHash == normalize_promo_code("renamed")[2]
    assert PromoCode.find_current(promo.eventId, " renamed ", db_sess=db_session) is promo

    Event.get(sales_catalog.event.id, for_update=True, db_sess=db_session)
    with pytest.raises(PublicError) as error:
        PromoCode.add(admin, sales_catalog.event, "original", "fixed", 10, 8, EXPIRY)
    assert error.value.code == "promo_code_exists"
    PromoCode.get(promo.id, for_update=True, db_sess=db_session)
    promo.update(admin, sales_catalog.event, "ORIGINAL", "percent", 20, 8, EXPIRY, True, expected_version=promo.version)
    assert PromoCode.find_current(promo.eventId, "original", for_update=True, db_sess=db_session) is promo
    db_session.commit()
    assert promo.codeHash == original_hash
    assert db_session.query(PromoCodeAlias).count() == 2

    other_event = Event.new(admin, "Other promo scope", date(2026, 11, 21))
    Event.get(other_event.id, for_update=True, db_sess=db_session)
    other = PromoCode.add(admin, other_event, "original", "fixed", 10, 8, EXPIRY)
    db_session.commit()
    assert other.id != promo.id
    assert other.codeHash == promo.codeHash


def test_promo_creation_and_rename_follow_outer_rollback(db_session: Session, admin: User, sales_catalog: SalesCatalog):
    from bafser import Log

    from data.event import Event
    from data.sales.promo import PromoCode, PromoCodeAlias

    before_logs = db_session.query(Log).count()
    Event.get(sales_catalog.event.id, for_update=True, db_sess=db_session)
    staged = PromoCode.add(admin, sales_catalog.event, "STAGED", "percent", 20, 8, EXPIRY)
    db_session.flush()
    assert db_session.query(PromoCodeAlias).filter_by(promoCodeId=staged.id).count() == 1
    db_session.rollback()
    assert db_session.query(PromoCode).count() == 0
    assert db_session.query(PromoCodeAlias).count() == 0
    assert db_session.query(Log).count() == before_logs

    Event.get(sales_catalog.event.id, for_update=True, db_sess=db_session)
    saved = PromoCode.add(admin, sales_catalog.event, "SAVED", "percent", 20, 8, EXPIRY)
    db_session.commit()
    before_logs = db_session.query(Log).count()
    Event.get(sales_catalog.event.id, for_update=True, db_sess=db_session)
    PromoCode.get(saved.id, for_update=True, db_sess=db_session)
    saved.update(admin, sales_catalog.event, "ROLLED_BACK", "fixed", 30, 9, EXPIRY, False, expected_version=saved.version)
    db_session.flush()
    assert db_session.query(PromoCodeAlias).count() == 2
    db_session.rollback()
    assert (saved.code, saved.kind, saved.value, saved.maxUses, saved.enabled, saved.version) == ("SAVED", "percent", 20, 8, True, 1)
    assert db_session.query(PromoCodeAlias).count() == 1
    assert db_session.query(Log).count() == before_logs


@pytest.mark.parametrize("mutation", ["rename", "delete"])
def test_permanent_promo_alias_cannot_be_changed_or_deleted(db_session: Session, promo: PromoCode, mutation: str):
    from data.sales.promo import PromoCodeAlias

    alias = db_session.query(PromoCodeAlias).filter_by(promoCodeId=promo.id).one()
    original_hash = alias.codeHash
    if mutation == "rename":
        alias.normalizedCode = "changed"
    else:
        db_session.delete(alias)
    with pytest.raises(ValueError):
        db_session.flush()
    db_session.rollback()
    assert db_session.query(PromoCodeAlias).filter_by(promoCodeId=promo.id).one().codeHash == original_hash


def test_promo_usage_counts_positions_and_retains_paid_or_unknown_reservations(
    db_session: Session, admin: User, sales_catalog: SalesCatalog, sale: Sale, promo: PromoCode
):
    from bafser import PublicError

    from data.event import Event
    from data.sales.order import Order
    from data.sales.order import OrderItem
    from data.sales.promo import PromoCode
    from data.sales.states import PaymentState, ReservationState
    from data.ticket import Ticket

    scenarios = [
        (PaymentState.paid, ReservationState.held, NOW, 2),
        (PaymentState.manual_review, ReservationState.released, NOW, 1),
        (PaymentState.unknown, ReservationState.held, None, 2),
        (PaymentState.closed, ReservationState.released, None, 1),
    ]
    paid_item = None
    for payment_state, reservation_state, paid_at, count in scenarios:
        order = Order(**_order_values(
            sale, total=80 * count, createdAt=NOW - timedelta(days=1), expiresAt=NOW - timedelta(hours=23),
            paymentState=payment_state, reservationState=reservation_state, paidAt=paid_at,
        ))
        db_session.add(order)
        db_session.flush()
        for position in range(1, count + 1):
            item = OrderItem(**_item_values(order, sales_catalog, promo, position=position, clientItemId=f"visitor-{position}"))
            db_session.add(item)
            if paid_item is None:
                paid_item = item
    undiscounted = Order(**_order_values(sale))
    db_session.add(undiscounted)
    db_session.flush()
    db_session.add(OrderItem(**_item_values(undiscounted, sales_catalog)))
    db_session.flush()
    assert paid_item is not None
    ticket = Ticket(
        createdDate=NOW, createdById=None, eventId=sales_catalog.event.id, typeId=sales_catalog.variant.id,
        code="PAID-PROMO", orderItemId=paid_item.id, price=paid_item.finalPrice, promocode=paid_item.promoCode,
    )
    db_session.add(ticket)
    db_session.commit()

    Event.get(sales_catalog.event.id, for_update=True, db_sess=db_session)
    PromoCode.get(promo.id, for_update=True, db_sess=db_session)
    assert promo.usage(sales_catalog.event) == {"paid": 3, "held": 2, "remaining": 3}
    assert ticket.delete(admin, commit=False)
    db_session.commit()
    Event.get(sales_catalog.event.id, for_update=True, db_sess=db_session)
    PromoCode.get(promo.id, for_update=True, db_sess=db_session)
    assert promo.usage(sales_catalog.event) == {"paid": 3, "held": 2, "remaining": 3}
    with pytest.raises(PublicError) as error:
        promo.update(admin, sales_catalog.event, promo.code, promo.kind, promo.value, 4, EXPIRY, True, expected_version=promo.version)
    assert error.value.code == "promo_limit_in_use"
    assert (promo.maxUses, promo.version) == (8, 1)
    promo.update(admin, sales_catalog.event, promo.code, promo.kind, promo.value, 5, EXPIRY, True, expected_version=promo.version)
    db_session.commit()
    Event.get(sales_catalog.event.id, for_update=True, db_sess=db_session)
    PromoCode.get(promo.id, for_update=True, db_sess=db_session)
    assert promo.usage(sales_catalog.event) == {"paid": 3, "held": 2, "remaining": 0}


def test_changing_promo_terms_does_not_rewrite_reserved_item(
    db_session: Session, admin: User, sales_catalog: SalesCatalog, sale: Sale, promo: PromoCode
):
    from data.event import Event
    from data.sales.order import Order
    from data.sales.order import OrderItem
    from data.sales.promo import PromoCode

    order = Order(**_order_values(sale, total=80))
    db_session.add(order)
    db_session.flush()
    item = OrderItem(**_item_values(order, sales_catalog, promo))
    db_session.add(item)
    db_session.commit()
    Event.get(sales_catalog.event.id, for_update=True, db_sess=db_session)
    PromoCode.get(promo.id, for_update=True, db_sess=db_session)
    promo.update(admin, sales_catalog.event, "FUTURE", "fixed", 40, 8, NOW - timedelta(seconds=1), False, expected_version=promo.version)
    db_session.commit()
    db_session.expire(item)
    assert (item.promoCodeId, item.promoCode, item.promoKind, item.promoValue, item.promoVersion) == (
        promo.id, "ORIGINAL", "percent", 20, 1,
    )
    assert (item.basePrice, item.discountAmount, item.finalPrice, order.total) == (100, 20, 80, 80)
    assert (promo.code, promo.kind, promo.value, promo.enabled, promo.version) == ("FUTURE", "fixed", 40, False, 2)


@pytest.mark.parametrize(
    "record_index,field,value",
    [
        (0, "total", 101), (0, "buyerEmail", "changed@example.test"), (0, "requestId", "changed-request"),
        (0, "accessTokenHash", b"3" * 32), (0, "expiresAt", NOW + timedelta(hours=1)),
        (1, "personName", "Changed visitor"), (1, "dayOffsets", [0, 1]), (1, "typeName", "Changed type"),
        (1, "finalPrice", 99), (1, "clientItemId", "another-visitor"),
        (2, "merchantOrderId", "changed-operation"), (2, "expectedAmountKopecks", 10100), (2, "number", 2),
    ],
)
def test_financial_intent_and_snapshots_are_immutable_after_reload(
    db_session: Session, financial_records: tuple[Order, OrderItem, PaymentAttempt], record_index: int, field: str, value: Any
):
    record = financial_records[record_index]
    original = getattr(record, field)
    db_session.expire(record)
    setattr(record, field, value)
    with pytest.raises(ValueError):
        db_session.flush()
    db_session.rollback()
    assert getattr(record, field) == original


@pytest.mark.parametrize("record_index", [0, 1, 2])
def test_financial_history_cannot_be_deleted(
    db_session: Session, financial_records: tuple[Order, OrderItem, PaymentAttempt], record_index: int
):
    record = financial_records[record_index]
    record_id = record.id
    db_session.delete(record)
    with pytest.raises(ValueError):
        db_session.flush()
    db_session.rollback()
    assert type(record).get(record_id, db_sess=db_session) is record


@pytest.mark.parametrize("fact", ["paidAt", "issuedAt", "bankOrderId"])
@pytest.mark.parametrize("clear", [False, True])
def test_confirmed_payment_and_issue_facts_cannot_be_replaced(
    db_session: Session, financial_records: tuple[Order, OrderItem, PaymentAttempt], fact: str, clear: bool
):
    order, _, attempt = financial_records
    record = attempt if fact == "bankOrderId" else order
    original = "bank-original" if fact == "bankOrderId" else NOW
    setattr(record, fact, original)
    db_session.commit()
    db_session.expire(record)
    replacement = "bank-other" if fact == "bankOrderId" else NOW + timedelta(seconds=1)
    setattr(record, fact, None if clear else replacement)
    with pytest.raises(ValueError):
        db_session.flush()
    db_session.rollback()
    assert getattr(record, fact) == original


def test_unknown_payment_occupies_slot_until_closed(
    db_session: Session, financial_records: tuple[Order, OrderItem, PaymentAttempt]
):
    from sqlalchemy.exc import IntegrityError

    from data.sales.payment import PaymentAttempt
    from data.sales.states import PaymentState

    order, _, attempt = financial_records
    attempt.state = PaymentState.unknown
    db_session.commit()
    with pytest.raises(IntegrityError):
        with db_session.begin_nested():
            db_session.add(PaymentAttempt(**_payment_values(order, number=2)))
            db_session.flush()
    assert (attempt.state, attempt.activeSlot) == (PaymentState.unknown, 1)
    assert db_session.query(PaymentAttempt).count() == 1

    attempt.state = PaymentState.closed
    attempt.activeSlot = None
    db_session.commit()
    retry = PaymentAttempt(**_payment_values(order, number=2))
    db_session.add(retry)
    db_session.commit()
    retry.state = PaymentState.closed
    retry.activeSlot = None
    db_session.commit()
    db_session.add(PaymentAttempt(**_payment_values(order, number=3)))
    db_session.commit()
    assert db_session.query(PaymentAttempt).filter_by(orderId=order.id, activeSlot=1).count() == 1
    assert db_session.query(PaymentAttempt).filter_by(orderId=order.id, activeSlot=None).count() == 2


@pytest.mark.parametrize("state", ["registering", "pending", "unknown", "manual_review", "paid", "closed"])
def test_payment_slot_and_state_must_agree_in_database(db_session: Session, sale: Sale, state: str):
    from data.sales.order import Order
    from data.sales.payment import PaymentAttempt

    order = Order(**_order_values(sale))
    db_session.add(order)
    db_session.commit()
    active_slot = None if state in ("paid", "closed") else 1
    db_session.execute(PaymentAttempt.__table__.insert().values(**_payment_values(order, state=state, activeSlot=active_slot)))
    db_session.commit()
    with _expect_constraint_rejection():
        with db_session.begin_nested():
            db_session.execute(PaymentAttempt.__table__.insert().values(**_payment_values(
                order, number=2, state=state, activeSlot=1 if active_slot is None else None,
            )))
    assert db_session.query(PaymentAttempt).count() == 1


@pytest.mark.parametrize(
    "changes",
    [{"total": 0}, {"total": None}, {"total": 92233720368547759}, {"currency": "USD"}, {"expiresAt": NOW}, {"accessExpiresAt": NOW}],
)
def test_invalid_order_money_and_expiry_are_rejected_by_database(db_session: Session, sale: Sale, changes: dict[str, Any]):
    from data.sales.order import Order

    with _expect_constraint_rejection():
        with db_session.begin_nested():
            db_session.execute(Order.__table__.insert().values(**_order_values(sale, **changes)))
    assert db_session.query(Order).count() == 0
    assert sale.enabled is False


@pytest.mark.parametrize(
    "changes",
    [
        {"basePrice": None}, {"basePrice": 0, "discountAmount": 0, "finalPrice": 0},
        {"discountAmount": -1, "finalPrice": 101}, {"discountAmount": 100, "finalPrice": 0}, {"finalPrice": 79},
        {"promoCodeId": None}, {"promoCode": None}, {"promoKind": None}, {"promoValue": None}, {"promoVersion": None},
        {"promoValue": 101}, {"promoKind": "fixed", "promoValue": 0}, {"promoVersion": 0},
        {"discountAmount": 0, "finalPrice": 100},
    ],
)
def test_invalid_item_money_and_incomplete_promo_snapshots_are_rejected_by_database(
    db_session: Session, sale: Sale, sales_catalog: SalesCatalog, promo: PromoCode, changes: dict[str, Any]
):
    from data.sales.order import Order
    from data.sales.order import OrderItem

    order = Order(**_order_values(sale, total=80))
    db_session.add(order)
    db_session.commit()
    with _expect_constraint_rejection():
        with db_session.begin_nested():
            db_session.execute(OrderItem.__table__.insert().values(**_item_values(order, sales_catalog, promo, **changes)))
    assert db_session.query(OrderItem).count() == 0
    assert Order.get(order.id, db_sess=db_session) is order


@pytest.mark.parametrize(
    "changes",
    [
        {"expectedAmountKopecks": 0}, {"expectedAmountKopecks": 99}, {"expectedAmountKopecks": 101},
        {"expectedAmountKopecks": None}, {"paidAmountKopecks": -1}, {"refundedAmountKopecks": -1},
        {"paidAmountKopecks": 100, "refundedAmountKopecks": 101}, {"currency": "USD"}, {"activeSlot": 2},
        {"state": "not_started"}, {"number": 0}, {"startRequestId": None}, {"gatewayFingerprint": None},
    ],
)
def test_invalid_payment_amounts_and_states_are_rejected_by_database(
    db_session: Session, sale: Sale, changes: dict[str, Any]
):
    from data.sales.order import Order
    from data.sales.payment import PaymentAttempt

    order = Order(**_order_values(sale))
    db_session.add(order)
    db_session.commit()
    with _expect_constraint_rejection():
        with db_session.begin_nested():
            db_session.execute(PaymentAttempt.__table__.insert().values(**_payment_values(order, **changes)))
    assert db_session.query(PaymentAttempt).count() == 0


def test_bank_facts_preserve_partial_ruble_refund(db_session: Session, financial_records: tuple[Order, OrderItem, PaymentAttempt]):
    from data.sales.states import PaymentState

    order, _, attempt = financial_records
    attempt.state = PaymentState.paid
    attempt.activeSlot = None
    attempt.paidAmountKopecks = 10000
    attempt.refundedAmountKopecks = 1
    db_session.commit()
    db_session.expire(attempt)
    assert (order.total, attempt.expectedAmountKopecks, attempt.paidAmountKopecks, attempt.refundedAmountKopecks) == (100, 10000, 10000, 1)
