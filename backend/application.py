import sys

# isort: off
import bafser_config
# isort: on

from bafser import AppConfig, ImageProcessingConfig, TrustedClientIP, create_app

from services.sales.contracts import normalize_buyer_email
from services.sales.runtime import build_sales_runtime, load_sales_config
from services.sales.worker import WorkerConfig


def create_application(*, register_routes: bool, run_server: bool = False):
    sales_config = load_sales_config(bafser_config.deployment_env, private_dir=bafser_config.STORAGE_DIR / "sales")
    sales_runtime = build_sales_runtime(sales_config, bafser_config.deployment_env)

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
        BATCH_REQUESTS=True,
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
    config.add("SALES_DELIVERY_CONFIG", sales_runtime.delivery)
    config.add("SALES_WORKER_CONFIG", WorkerConfig())
    if bafser_config.stage_mode and sales_config.enabled:
        stage_email = bafser_config.deployment_env["STAGE_BUYER_EMAIL"].strip()
        if stage_email != "*":
            config.add("STAGE_BUYER_EMAIL", normalize_buyer_email(stage_email))
    if sales_config.configured:
        config.add_data_folder("SALES_PRIVATE_DIR", str(sales_config.private_dir), mode=0o700)
        config.add_data_folder("SALES_CATALOG_DIR", str(sales_config.catalog_dir), mode=0o755)

    app, run = create_app(__name__, config, register_routes=register_routes)
    app.extensions["sales_gateway"] = sales_runtime.gateway
    app.extensions["sales_mail_transport"] = sales_runtime.mail_transport

    if config.DEV_MODE:
        from scripts.init_dev_values import init_dev_values
    else:
        init_dev_values = None
    run(run_server, init_dev_values=init_dev_values, port=5001)
    return app
