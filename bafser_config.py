import os
import sys
from pathlib import Path

from dotenv import dotenv_values, load_dotenv

PROJECT_DIR = Path(__file__).resolve().parent
stage_env_path = PROJECT_DIR / ".timeweb-stage.env"
stage_mode = stage_env_path.exists() or stage_env_path.is_symlink()
if stage_mode:
    if "DB_PASSWORD_FILE" in os.environ:
        # bafser gives this process variable priority over an explicit db_path.
        raise RuntimeError("The stage cannot inherit DB_PASSWORD_FILE")
    deployment_env = {key: value for key, value in dotenv_values(stage_env_path, interpolate=False).items() if value is not None}
    db_path = deployment_env["DBPATH"]
    if not db_path or db_path.startswith("ENV:"):
        raise ValueError("The stage needs an explicit DBPATH")
else:
    load_dotenv(PROJECT_DIR / ".env", override=False)
    deployment_env = os.environ
    db_path = "ENV:DBPATH"
dev_mode = not stage_mode and "dev" in sys.argv

storage_override = deployment_env.get("TICKETSYSTEM_STORAGE_DIR")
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
client_ip_header = deployment_env.get("TICKETSYSTEM_CLIENT_IP_HEADER") or None
client_ip_networks = tuple(value.strip() for value in deployment_env.get("TICKETSYSTEM_CLIENT_IP_NETWORKS", "").split(",") if value.strip())
client_ip_proxy_value = deployment_env.get("TICKETSYSTEM_CLIENT_IP_PROXIES", "1")
if not client_ip_proxy_value.isascii() or not client_ip_proxy_value.isdecimal() or int(client_ip_proxy_value) < 1:
    raise ValueError("TICKETSYSTEM_CLIENT_IP_PROXIES must be a positive integer")
client_ip_proxies = int(client_ip_proxy_value)
if client_ip_header is None and client_ip_networks:
    raise ValueError("Set TICKETSYSTEM_CLIENT_IP_HEADER together with trusted networks")
