"""Build the sales adapters used by both WSGI and the cron worker."""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from integrations.alfa import AlfaConfig, AlfaGateway, AlfaReceiptProfile
from integrations.mail import MailConfig, SMTPConfig, SMTPMailTransport
from services.sales.config import SalesConfig
from services.sales.delivery import DeliveryConfig
from services.sales.spool import SpoolConfig

_PREFIX = "TICKETSYSTEM_SALES_"


@dataclass(frozen=True)
class SalesRuntime:
    gateway: AlfaGateway | None = None
    mail_transport: SMTPMailTransport | None = None
    delivery: DeliveryConfig | None = None


def load_sales_config(env: Mapping[str, str], *, private_dir: Path) -> SalesConfig:
    enabled = env.get(_PREFIX + "ENABLED", "0")
    if enabled not in ("0", "1"):
        raise ValueError(_PREFIX + "ENABLED must be 0 or 1")
    catalog_dir = env.get(_PREFIX + "CATALOG_DIR")
    seller_id = _integer(env, "SELLER_ID", minimum=1) if _PREFIX + "SELLER_ID" in env else None
    return SalesConfig(
        enabled=enabled == "1",
        seller_id=seller_id,
        public_origin=env.get(_PREFIX + "PUBLIC_ORIGIN"),
        catalog_dir=Path(catalog_dir) if catalog_dir is not None else None,
        private_dir=private_dir,
        max_tickets=_integer(env, "MAX_TICKETS", default=SalesConfig.max_tickets, minimum=1),
        reservation_seconds=_integer(env, "RESERVATION_SECONDS", default=SalesConfig.reservation_seconds, minimum=1),
        access_seconds=_integer(env, "ACCESS_SECONDS", default=SalesConfig.access_seconds, minimum=1),
        quote_rate=_integer(env, "QUOTE_RATE", default=SalesConfig.quote_rate, minimum=1),
        order_rate=_integer(env, "ORDER_RATE", default=SalesConfig.order_rate, minimum=1),
        status_rate=_integer(env, "STATUS_RATE", default=SalesConfig.status_rate, minimum=1),
        payment_rate=_integer(env, "PAYMENT_RATE", default=SalesConfig.payment_rate, minimum=1),
        callback_rate=_integer(env, "CALLBACK_RATE", default=SalesConfig.callback_rate, minimum=1),
    )


def build_sales_runtime(sales: SalesConfig, env: Mapping[str, str]) -> SalesRuntime:
    if sales.enabled and not sales.configured:
        raise ValueError("Enabled sales require a seller, a public origin and persistent catalog and private directories")

    gateway = None
    mail_transport = None
    delivery = None
    # A pause stops new orders while allowing existing orders to settle and be delivered.
    if sales.enabled or any(key.startswith(_PREFIX + "ALFA_") for key in env):
        if sales.public_origin is None:
            raise ValueError(_PREFIX + "PUBLIC_ORIGIN is required for Alfa")
        result_url = sales.public_origin + "/tickets/result"
        gateway = AlfaGateway(AlfaConfig(
            api_base=_required(env, "ALFA_API_BASE"),
            user_name=_required(env, "ALFA_USER_NAME"),
            password=_required(env, "ALFA_PASSWORD"),
            public_origin=sales.public_origin,
            return_url=result_url,
            fail_url=result_url,
            payment_origins=tuple(origin.strip() for origin in _required(env, "ALFA_PAYMENT_ORIGINS").split(",")),
            expiration_timezone=_required(env, "ALFA_EXPIRATION_TIMEZONE"),
            registration_enabled=True,
            receipt=AlfaReceiptProfile(
                tax_system=_integer(env, "ALFA_TAX_SYSTEM"),
                tax_type=_integer(env, "ALFA_TAX_TYPE"),
                payment_method=_integer(env, "ALFA_PAYMENT_METHOD"),
                payment_object=_integer(env, "ALFA_PAYMENT_OBJECT"),
            ),
            timeout_seconds=_integer(env, "ALFA_TIMEOUT_SECONDS", default=10),
        ))

    if sales.enabled or any(key.startswith((_PREFIX + "SMTP_", _PREFIX + "MAIL_")) for key in env):
        if sales.private_dir is None:
            raise ValueError("A private sales directory is required for delivery")
        security = env.get(_PREFIX + "SMTP_SECURITY", "ssl")
        username = _required(env, "SMTP_USERNAME")
        mail_transport = SMTPMailTransport(SMTPConfig(
            host=env.get(_PREFIX + "SMTP_HOST", "smtp.timeweb.ru"),
            port=_integer(env, "SMTP_PORT", default=465 if security == "ssl" else 587),
            username=username,
            password=_required(env, "SMTP_PASSWORD"),
            security=security,
            timeout_seconds=_integer(env, "SMTP_TIMEOUT_SECONDS", default=20),
        ))
        delivery = DeliveryConfig(
            spool=SpoolConfig(sales.private_dir),
            mail=MailConfig(
                sender_email=env.get(_PREFIX + "MAIL_SENDER_EMAIL", username),
                support_email=_required(env, "MAIL_SUPPORT_EMAIL"),
                max_message_bytes=_integer(env, "MAIL_MAX_MESSAGE_BYTES"),
            ),
            max_tickets=sales.max_tickets,
            prepare_tickets_per_call=min(DeliveryConfig.prepare_tickets_per_call, sales.max_tickets),
        )
    return SalesRuntime(gateway, mail_transport, delivery)


def _required(env: Mapping[str, str], name: str) -> str:
    key = _PREFIX + name
    value = env.get(key)
    if not value or not value.strip():
        raise ValueError(key + " is required")
    return value


def _integer(env: Mapping[str, str], name: str, *, default: int | None = None, minimum: int = 0) -> int:
    key = _PREFIX + name
    if default is not None and key not in env:
        return default
    value = _required(env, name)
    if not value.isascii() or not value.isdecimal() or len(value) > 10:
        raise ValueError(key + " must be a nonnegative integer")
    number = int(value)
    if number < minimum:
        raise ValueError(f"{key} must be at least {minimum}")
    return number
