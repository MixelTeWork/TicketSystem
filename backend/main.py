import sys

# isort: off
import bafser_config
# isort: on

from bafser import AppConfig, create_app

from data.sales_config import SalesConfig
from data.sales_worker import WorkerConfig
from scripts.init_dev_values import init_dev_values

app, run = create_app(
    __name__,
    AppConfig(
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
    )
    .add_data_folder("FONTS_FOLDER", bafser_config.storage_path + "/fonts")
    .add_secret_key_rnd("API_SECRET_KEY", bafser_config.storage_path + "/secret_key_api.txt")
    .add_secret_key_rnd("SALES_SECRET_KEY", bafser_config.storage_path + "/secret_key_sales.txt"),
)

app.config["SALES_CONFIG"] = SalesConfig(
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
