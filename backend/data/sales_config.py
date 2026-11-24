from __future__ import annotations

from dataclasses import dataclass
from ipaddress import IPv4Address, IPv6Address
from pathlib import Path
from urllib.parse import urlsplit

from flask import current_app


def _canonical_host(host: str, *, bracketed: bool) -> bool:
    """Reject host spellings a browser would rewrite before sending its Origin."""
    if any(ord(char) <= 32 or ord(char) == 127 or char in "%/\\<>?@[]^|" for char in host):
        return False
    if bracketed:
        try:
            return IPv6Address(host).compressed == host
        except ValueError:
            return False
    if ":" in host:
        return False
    try:
        return IPv4Address(host).compressed == host
    except ValueError:
        # WHATWG accepts short/octal/hex IPv4 forms that ipaddress rejects.
        # A numeric final label triggers that browser parser, even in a DNS-like host.
        last = host.removesuffix(".").rsplit(".", 1)[-1]
        legacy_number = last.isdecimal() or last.startswith("0x") and all(char in "0123456789abcdef" for char in last[2:])
        return bool(last) and not legacy_number


@dataclass(frozen=True)
class SalesConfig:
    """Deployment-owned guest sales settings; enabling real payments is a separate gate."""

    enabled: bool = False
    seller_id: int | None = None
    public_origin: str | None = None
    catalog_dir: Path | None = None
    private_dir: Path | None = None
    max_tickets: int = 20
    reservation_seconds: int = 20 * 60
    access_seconds: int = 24 * 60 * 60
    quote_rate: int = 60
    order_rate: int = 30
    status_rate: int = 120

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise ValueError("Sales enabled must be boolean")
        if self.seller_id is not None and (type(self.seller_id) is not int or self.seller_id < 1):
            raise ValueError("Sales seller ID must be positive")
        for number in (self.max_tickets, self.reservation_seconds, self.access_seconds, self.quote_rate, self.order_rate, self.status_rate):
            if type(number) is not int or number < 1:
                raise ValueError("Sales limits must be positive integers")
        if any(rate >= 2**31 - 1 for rate in (self.quote_rate, self.order_rate, self.status_rate)):
            raise ValueError("Sales rates must fit the saturated INT32 counter")
        if self.access_seconds < self.reservation_seconds:
            raise ValueError("Order access must outlive the reservation")
        for path in (self.catalog_dir, self.private_dir):
            if path is not None and not path.is_absolute():
                raise ValueError("Sales directories must be absolute")
        if self.catalog_dir is not None and self.private_dir is not None:
            public, private = self.catalog_dir.resolve(), self.private_dir.resolve()
            if public == private or private.is_relative_to(public) or public.is_relative_to(private):
                raise ValueError("Public catalog and protected sales files must have separate directories")
        if self.public_origin is not None:
            parsed = urlsplit(self.public_origin)
            hostname = parsed.hostname
            port = parsed.port  # Validate nonnumeric/out-of-range ports before accepting the origin.
            if (
                parsed.scheme != "https"
                or not hostname
                or parsed.username is not None
                or parsed.password is not None
                or parsed.path
                or parsed.query
                or parsed.fragment
                or self.public_origin != f"https://{parsed.netloc.lower()}"
                or port in (0, 443)
                or parsed.netloc.endswith(":")
                or not self.public_origin.isascii()
                or port is not None
                and parsed.netloc.rsplit(":", 1)[1] != str(port)
                or not _canonical_host(hostname, bracketed=parsed.netloc.startswith("["))
            ):
                raise ValueError("Sales public origin must be a canonical ASCII HTTPS origin without a path or default port")

    @property
    def configured(self) -> bool:
        return self.seller_id is not None and self.public_origin is not None and self.catalog_dir is not None and self.private_dir is not None


def get_sales_config() -> SalesConfig:
    value = current_app.config.get("SALES_CONFIG")
    if value is None:
        return SalesConfig()
    if not isinstance(value, SalesConfig):
        raise ValueError("SALES_CONFIG must be a SalesConfig instance")
    return value
