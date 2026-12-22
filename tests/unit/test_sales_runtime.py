from dataclasses import replace

import pytest

from integrations.alfa import AlfaReceiptProfile
from services.sales.config import SalesConfig
from services.sales.runtime import SalesRuntime, build_sales_runtime


@pytest.fixture
def sales(tmp_path):
    return SalesConfig(
        enabled=True, seller_id=1, public_origin="https://shop.example.test",
        catalog_dir=tmp_path / "catalog", private_dir=tmp_path / "private", max_tickets=2,
    )


@pytest.fixture
def profiles():
    return {
        "TICKETSYSTEM_SALES_ALFA_API_BASE": "https://alfa.rbsuat.com/payment/rest",
        "TICKETSYSTEM_SALES_ALFA_USER_NAME": "r-disposable-api",
        "TICKETSYSTEM_SALES_ALFA_PASSWORD": "fake-bank-credential",
        "TICKETSYSTEM_SALES_ALFA_PAYMENT_ORIGINS": "https://bank.example.test, https://bank2.example.test",
        "TICKETSYSTEM_SALES_ALFA_EXPIRATION_TIMEZONE": "Europe/Moscow",
        "TICKETSYSTEM_SALES_ALFA_TAX_SYSTEM": "1",
        "TICKETSYSTEM_SALES_ALFA_TAX_TYPE": "0",
        "TICKETSYSTEM_SALES_ALFA_PAYMENT_METHOD": "4",
        "TICKETSYSTEM_SALES_ALFA_PAYMENT_OBJECT": "4",
        "TICKETSYSTEM_SALES_SMTP_USERNAME": "tickets@example.test",
        "TICKETSYSTEM_SALES_SMTP_PASSWORD": "fake-mail-credential",
        "TICKETSYSTEM_SALES_MAIL_SUPPORT_EMAIL": "support@example.test",
        "TICKETSYSTEM_SALES_MAIL_MAX_MESSAGE_BYTES": "90000",
    }


def test_cart_configuration_cannot_exceed_the_supported_order_size():
    assert SalesConfig().max_tickets == 20
    with pytest.raises(ValueError, match="Cart limit"):
        SalesConfig(max_tickets=21)


def test_disabled_sales_need_no_credentials():
    assert build_sales_runtime(SalesConfig(), {}) == SalesRuntime()


@pytest.mark.parametrize("enabled", [True, False])
def test_configured_profiles_also_process_existing_orders_while_sales_paused(sales, profiles, enabled):
    runtime = build_sales_runtime(replace(sales, enabled=enabled), profiles)
    assert runtime.gateway and runtime.mail_transport and runtime.delivery
    gateway = runtime.gateway.config
    smtp = runtime.mail_transport.config
    delivery = runtime.delivery
    assert gateway.registration_enabled
    assert gateway.return_url == gateway.fail_url == "https://shop.example.test/tickets/result"
    assert gateway.payment_origins == ("https://bank.example.test", "https://bank2.example.test")
    assert gateway.receipt == AlfaReceiptProfile(tax_system=1, tax_type=0, payment_method=4, payment_object=4)
    assert gateway.expiration_timezone == "Europe/Moscow"
    assert (smtp.host, smtp.port, smtp.security) == ("smtp.timeweb.ru", 465, "ssl")
    assert delivery.mail.sender_email == smtp.username
    assert delivery.mail.max_message_bytes == 90_000
    assert delivery.spool.private_dir == sales.private_dir
    assert delivery == build_sales_runtime(replace(sales, max_tickets=20), profiles).delivery
    for configured in (runtime, gateway, smtp):
        assert "fake-bank-credential" not in repr(configured) and "fake-mail-credential" not in repr(configured)


def test_starttls_without_an_active_banking_profile(sales, profiles):
    mail = {key: value for key, value in profiles.items() if "_ALFA_" not in key}
    mail["TICKETSYSTEM_SALES_SMTP_SECURITY"] = "starttls"
    runtime = build_sales_runtime(replace(sales, enabled=False), mail)
    assert runtime.gateway is None
    assert runtime.mail_transport and runtime.mail_transport.config.port == 587
    assert runtime.delivery is not None


def test_enabled_sales_require_base_configuration(profiles):
    with pytest.raises(ValueError, match="Enabled sales require"):
        build_sales_runtime(SalesConfig(enabled=True), profiles)


def test_default_mail_limit(sales, profiles):
    del profiles["TICKETSYSTEM_SALES_MAIL_MAX_MESSAGE_BYTES"]
    delivery = build_sales_runtime(sales, profiles).delivery
    assert delivery and delivery.mail.max_message_bytes == 20_000_000


@pytest.mark.parametrize("name", ["ALFA_PASSWORD", "SMTP_PASSWORD", "ALFA_PAYMENT_METHOD"])
def test_enabled_sales_reject_incomplete_profiles(sales, profiles, name):
    key = "TICKETSYSTEM_SALES_" + name
    del profiles[key]
    with pytest.raises(ValueError, match=key):
        build_sales_runtime(sales, profiles)


def test_profile_error_only_names_the_setting(sales, profiles):
    key = "TICKETSYSTEM_SALES_MAIL_MAX_MESSAGE_BYTES"
    profiles[key] = "private-error-canary"
    with pytest.raises(ValueError, match=key) as error:
        build_sales_runtime(sales, profiles)
    assert "private-error-canary" not in str(error.value)
