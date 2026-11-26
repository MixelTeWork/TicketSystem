import sys

# isort: off
import bafser_config
# isort: on

from bafser import AppConfig, ImageProcessingConfig, TrustedClientIP, create_app

from scripts.init_dev_values import init_dev_values
from services.sales.config import SalesConfig
from services.sales.worker import WorkerConfig

sales_config = SalesConfig(
    enabled=bafser_config.sales_enabled,
    seller_id=bafser_config.sales_seller_id,
    public_origin=bafser_config.sales_public_origin,
    catalog_dir=bafser_config.sales_catalog_dir,
    private_dir=bafser_config.STORAGE_DIR / "sales",
    max_tickets=bafser_config.sales_max_tickets,
    reservation_seconds=bafser_config.sales_reservation_seconds,
    access_seconds=bafser_config.sales_access_seconds,
    quote_rate=bafser_config.sales_quote_rate,
    order_rate=bafser_config.sales_order_rate,
    status_rate=bafser_config.sales_status_rate,
    payment_rate=bafser_config.sales_payment_rate,
    callback_rate=bafser_config.sales_callback_rate,
)

config = AppConfig(
    FRONTEND_FOLDER=bafser_config.frontend_folder,
    CACHE_MAX_AGE=31536000,
    MESSAGE_TO_FRONTEND="",
    DEV_MODE=bafser_config.dev_mode,
    DELAY_MODE="delay" in sys.argv,
    JWT_COOKIE_CSRF_PROTECT=True,
    JWT_COOKIE_SAMESITE="Lax",
    JWT_COOKIE_SECURE=not bafser_config.dev_mode,
    AUTO_SETUP=bafser_config.dev_mode,
    MULTIPROCESS_LOGGING=not bafser_config.dev_mode,
    HEALTH_ROUTE=True,
    MAX_IMAGE_BYTES=20 * 1024 * 1024,
    IMAGE_PROCESSING=ImageProcessingConfig(resize=False, max_width=8192, max_height=8192),
    CLIENT_IP=TrustedClientIP(
        header=bafser_config.client_ip_header,
        trusted_networks=bafser_config.client_ip_networks,
        proxies=bafser_config.client_ip_proxies,
    )
    if bafser_config.client_ip_header is not None
    else None,
)
config.add_data_folder("FONTS_FOLDER", bafser_config.storage_path + "/fonts", mode=0o700)
config.add_secret_key_rnd("API_SECRET_KEY", bafser_config.storage_path + "/secret_key_api.txt")
config.add_secret_key_rnd("RATE_LIMIT_SECRET_KEY", bafser_config.storage_path + "/rate_limit_secret_key.txt")
config.add("SALES_CONFIG", sales_config)
if sales_config.configured:
    config.add_data_folder("SALES_PRIVATE_DIR", str(sales_config.private_dir), mode=0o700)
    config.add_data_folder("SALES_CATALOG_DIR", str(sales_config.catalog_dir), mode=0o755)

app, run = create_app(__name__, config)
if bafser_config.sales_enabled and not app.config["SALES_CONFIG"].configured:
    raise ValueError("Enabled sales require seller, public origin and an absolute persistent catalog directory")

# The real merchant profile is installed only after the separate bank/fiscal qualification.
app.extensions["sales_gateway"] = None
app.extensions["sales_mail_transport"] = None
app.config["SALES_DELIVERY_CONFIG"] = None
app.config["SALES_WORKER_CONFIG"] = WorkerConfig()
if bafser_config.sales_enabled and not app.testing:
    raise ValueError("Real payment profile qualification is required before enabling public sales")

run(__name__ == "__main__", init_dev_values=init_dev_values, port=5001)
