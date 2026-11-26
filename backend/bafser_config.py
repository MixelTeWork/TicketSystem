import os
import sys
from pathlib import Path
from typing import overload

from dotenv import load_dotenv

PROJECT_DIR = Path(__file__).resolve().parent
load_dotenv(PROJECT_DIR / ".env", override=False)
dev_mode = "dev" in sys.argv

storage_override = os.environ.get("TICKETSYSTEM_STORAGE_DIR")
if storage_override is None:
    if not dev_mode:
        raise ValueError("Set TICKETSYSTEM_STORAGE_DIR to the absolute persistent storage directory")
    STORAGE_DIR = PROJECT_DIR / "storage"
else:
    if not storage_override.strip():
        raise ValueError("TICKETSYSTEM_STORAGE_DIR must not be empty")
    STORAGE_DIR = Path(storage_override)
    if not STORAGE_DIR.is_absolute():
        raise ValueError("TICKETSYSTEM_STORAGE_DIR must be an absolute path")
    STORAGE_DIR = STORAGE_DIR.resolve()
if not dev_mode and "--setup" not in sys.argv and not STORAGE_DIR.is_dir():
    raise ValueError("The configured persistent storage directory is missing; run setup before starting workers")
storage_path = str(STORAGE_DIR)

db_dev_path = storage_path + "/db/dev.db"
db_path = "ENV:DBPATH"
db_mysql = True
sql_echo = False
datetime_utc = True
allow_unsupported_for_update_clause = None

use_alembic = True
migrations_folder = str(PROJECT_DIR / "alembic")
frontend_folder = str(PROJECT_DIR / "build")

log_info_path = storage_path + "/logs/log_info.csv"
log_requests_path = storage_path + "/logs/log_requests.csv"
log_errors_path = storage_path + "/logs/log_errors.log"
log_frontend_path = storage_path + "/logs/log_frontend.log"
log_dashboard_path = storage_path + "/logs/log_dashboard.csv"

jwt_key_file_path = storage_path + "/secret_key_jwt.txt"
images_folder = storage_path + "/images"

login_page_url = "/login"
api_url = "/api/"

blueprints_package = "blueprints"
data_tables_package = "data"

# Set these only after checking the proxy chain on the hosting account.
client_ip_header = os.environ.get("TICKETSYSTEM_CLIENT_IP_HEADER") or None
client_ip_networks = tuple(value.strip() for value in os.environ.get("TICKETSYSTEM_CLIENT_IP_NETWORKS", "").split(",") if value.strip())
client_ip_proxy_value = os.environ.get("TICKETSYSTEM_CLIENT_IP_PROXIES", "1")
if not client_ip_proxy_value.isascii() or not client_ip_proxy_value.isdecimal() or int(client_ip_proxy_value) < 1:
    raise ValueError("TICKETSYSTEM_CLIENT_IP_PROXIES must be a positive integer")
client_ip_proxies = int(client_ip_proxy_value)
if client_ip_header is None and client_ip_networks:
    raise ValueError("Set TICKETSYSTEM_CLIENT_IP_HEADER together with trusted networks")


@overload
def _sales_integer(name: str, default: int) -> int: ...


@overload
def _sales_integer(name: str, default: None) -> int | None: ...


def _sales_integer(name: str, default: int | None) -> int | None:
    value = os.environ.get("TICKETSYSTEM_SALES_" + name)
    if value is None:
        return default
    if not value.isascii() or not value.isdecimal() or int(value) < 1:
        raise ValueError("TICKETSYSTEM_SALES_" + name + " must be a positive integer")
    return int(value)


sales_enabled_value = os.environ.get("TICKETSYSTEM_SALES_ENABLED", "0")
if sales_enabled_value not in ("0", "1"):
    raise ValueError("TICKETSYSTEM_SALES_ENABLED must be 0 or 1")
sales_enabled = sales_enabled_value == "1"
sales_seller_id = _sales_integer("SELLER_ID", None)
sales_public_origin = os.environ.get("TICKETSYSTEM_SALES_PUBLIC_ORIGIN")
sales_catalog_value = os.environ.get("TICKETSYSTEM_SALES_CATALOG_DIR")
sales_catalog_dir = Path(sales_catalog_value) if sales_catalog_value is not None else None
sales_max_tickets = _sales_integer("MAX_TICKETS", 20)
sales_reservation_seconds = _sales_integer("RESERVATION_SECONDS", 20 * 60)
sales_access_seconds = _sales_integer("ACCESS_SECONDS", 24 * 60 * 60)
sales_quote_rate = _sales_integer("QUOTE_RATE", 60)
sales_order_rate = _sales_integer("ORDER_RATE", 30)
sales_status_rate = _sales_integer("STATUS_RATE", 120)
sales_payment_rate = _sales_integer("PAYMENT_RATE", 20)
sales_callback_rate = _sales_integer("CALLBACK_RATE", 60)
