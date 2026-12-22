"""Use the same explicitly selected environment for Timeweb WSGI, setup and cron."""

import argparse
import fcntl
import getpass
import hashlib
import re
import sys
import tempfile
from pathlib import Path
from threading import Lock

BASE = Path(__file__).resolve().parent
RELEASE = BASE / "release"
ENV_FILE = BASE / "stage.env"
STORAGE = BASE / "storage"
DB_MARKER = STORAGE / ".synthetic-db"
CATALOG = BASE / "catalog"
SHOP = BASE / "shop"
UAT_API = "https://alfa.rbsuat.com/payment/rest"
HOSTNAME = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,62}")
IDENTIFIER = re.compile(r"[A-Za-z0-9_]+")
CATALOG_FILE = re.compile(r"[0-9a-f]{32}\.json")


def load_stage():
    if not ENV_FILE.is_file() or ENV_FILE.stat().st_mode & 0o077:
        raise ValueError("Create stage.env in the package directory with permissions 600")
    link = RELEASE / ".timeweb-stage.env"
    if not link.is_symlink() or link.resolve() != ENV_FILE:
        raise ValueError("Run stage.sh prepare to link the isolated environment")
    for name in ("bafser_config", "application", "main"):
        module = sys.modules.get(name)
        if module is not None and Path(module.__file__).resolve() != RELEASE / f"{name}.py":
            raise RuntimeError("The stage needs its own mod_wsgi application group")
    if str(RELEASE) not in sys.path:
        sys.path.insert(0, str(RELEASE))
    import bafser_config as config

    env = config.deployment_env
    stage_host = env.get("STAGE_HOST", "")
    if not HOSTNAME.fullmatch(stage_host):
        raise ValueError("Set STAGE_HOST to a lowercase DNS name")
    if not IDENTIFIER.fullmatch(env.get("STAGE_DB_NAME", "")):
        raise ValueError("Set STAGE_DB_NAME to the name of the test database")
    if config.STORAGE_DIR != STORAGE or STORAGE.is_symlink() or CATALOG.is_symlink():
        raise ValueError("The stage must use its own storage and catalog directories")
    prefix = "TICKETSYSTEM_SALES_"
    if env.get(prefix + "ALFA_API_BASE", UAT_API) != UAT_API:
        raise ValueError("The package accepts only the Alfa UAT API")
    if env.get(prefix + "PUBLIC_ORIGIN", f"https://{stage_host}") != f"https://{stage_host}":
        raise ValueError("The UAT return origin must be https://STAGE_HOST")
    if env.get(prefix + "CATALOG_DIR", str(CATALOG)) != str(CATALOG):
        raise ValueError("The stage catalog must be in the package catalog directory")
    return config


def check_database(config, *, app_started=False, require_empty=False):
    from bafser import get_engine
    from bafser.utils import get_mysql_url
    from sqlalchemy import create_engine, text

    expected = config.deployment_env["STAGE_DB_NAME"]
    url = get_mysql_url(config.db_path)
    if url.database != expected:
        raise ValueError("The database in DBPATH must match STAGE_DB_NAME")
    if url.username != expected:
        raise ValueError("Use the individual Timeweb login for the stage database")
    engine = get_engine() if app_started else create_engine(url, connect_args={"connect_timeout": 10})
    try:
        with engine.connect() as connection:
            actual = connection.execute(text("SELECT DATABASE()")).scalar_one()
            if require_empty and connection.execute(
                text("SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = DATABASE()")
            ).scalar_one() != 0:
                raise ValueError("The first stage setup requires an empty database")
    finally:
        if not app_started:
            engine.dispose()
    if actual != expected:
        raise RuntimeError("MySQL selected a different database")
    return actual


def require_stage_database(config):
    if not DB_MARKER.is_file() or DB_MARKER.read_text(encoding="utf-8").strip() != config.deployment_env["STAGE_DB_NAME"]:
        raise ValueError("Run setup on an empty test database before using the stage")


def env_revision():
    stat = ENV_FILE.stat()
    return stat.st_ino, stat.st_mtime_ns, stat.st_size


def entrypoint_name():
    digest = hashlib.sha256(repr((str(BASE), env_revision())).encode()).hexdigest()[:20]
    return f"stage-{digest}.wsgi"


def routes(host):
    match = "^" + host.replace(".", r"\.") + r"(?::443)?$"
    entrypoint = entrypoint_name()
    pattern = entrypoint.replace(".", r"\.")
    template = (BASE / "timeweb-admin.htaccess").read_text(encoding="utf-8")
    marker = "# TicketSystem stage routes"
    if template.count(marker) != 1:
        raise ValueError("Invalid Timeweb routing template")
    stage = rf"""# BEGIN TicketSystem stage
<Files "{entrypoint}">
    WSGIPassAuthorization On
</Files>

RewriteCond %{{HTTP_HOST}} {match} [NC]
RewriteRule ^{pattern}(?:/|$) - [L]
RewriteCond %{{HTTP_HOST}} {match} [NC]
RewriteRule ^(?:index|stage-[0-9a-f]{{20}})\.wsgi(?:/|$) - [R=404,L,NC]

RewriteCond %{{HTTP_HOST}} {match} [NC]
RewriteRule ^ticketshop/catalog/tickets/[a-f0-9]{{64}}\.png$ - [END]
RewriteCond %{{HTTP_HOST}} {match} [NC]
RewriteRule ^ticketshop/catalog/tickets(?:/|$) - [R=404,L]

# Only the admin pages use its SPA. The storefront keeps its own routes.
RewriteCond %{{HTTP_HOST}} {match} [NC]
RewriteCond %{{REQUEST_METHOD}} ^(?:GET|HEAD)$
RewriteRule ^(?:(?:auth|events|scanner|profile|help|whats-new|staff|d|fonts|managers)(?:/.*)?)?$ build/stage/index.html [END]

RewriteCond %{{HTTP_HOST}} {match} [NC]
RewriteRule ^(.*)$ /{entrypoint}/$1 [QSA,PT,L]
# END TicketSystem stage"""
    return template.replace(marker, stage)


def prepare_ticket_directory(public):
    # The stage catalog stays private. Only the worker's random PNGs live under the shared web root.
    target = public / "ticketshop" / "catalog" / "tickets"
    if target.resolve() != target:
        raise ValueError("The ticket directory in public_html cannot use symlinks")
    link = CATALOG / "tickets"
    if link.is_symlink() and link.resolve() != target or link.exists() and not link.is_symlink():
        raise ValueError("Check the stage catalog/tickets link before publishing")
    for folder in (target.parent.parent, target.parent, target):
        if not folder.exists():
            folder.mkdir()
            folder.chmod(0o755)
    if not link.is_symlink():
        link.symlink_to(target, target_is_directory=True)


def publish(config, public_root):
    if not (STORAGE / ".admin-password-set").is_file():
        raise ValueError("Run stage.sh admin-password before publishing the stage")
    public = public_root.resolve(strict=True)
    if BASE.is_relative_to(public) or public.is_relative_to(BASE):
        raise ValueError("The package must be outside public_html")
    if not (public / "index.wsgi").is_file() or not (public / ".htaccess").is_file():
        raise ValueError("Select the existing TicketSystem public_html directory")
    from bafser import atomic_write
    from scripts.admin_build import activate, prepare

    htaccess = routes(config.deployment_env["STAGE_HOST"])
    prepare_ticket_directory(public)
    version = prepare(RELEASE, public)
    target = public / entrypoint_name()
    if target.is_symlink() or target.exists() and not target.read_text(encoding="utf-8").startswith("# TicketSystem stage\n"):
        raise ValueError("A different stage.wsgi already exists")
    template = (BASE / "stage.wsgi.in").read_text(encoding="utf-8")
    script = "# TicketSystem stage\n" + template
    for token, value in {
        "@BASE@": str(BASE),
        "@HOST@": config.deployment_env["STAGE_HOST"],
        "@SCRIPT@": "/" + target.name,
        "@ENV_REVISION@": env_revision(),
    }.items():
        script = script.replace(token, repr(value))
    compile(script, str(target), "exec")
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=public, prefix=".stage-", delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(script)
            file.flush()
            temporary.chmod(0o755)
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
    activate(public, "stage", version)
    atomic_write(BASE / "stage.htaccess", htaccess.encode("utf-8"), mode=0o644)
    print(f"Installed {target} and admin build {version}. Replace {public}/.htaccess with {BASE}/stage.htaccess.")


def serve(host):
    config = load_stage()
    if config.deployment_env["STAGE_HOST"] != host:
        raise RuntimeError("The WSGI entry point does not match STAGE_HOST")
    require_stage_database(config)
    from werkzeug.exceptions import NotFound
    from werkzeug.utils import send_from_directory

    backend = None
    lock = Lock()

    def application(environ, start_response):
        nonlocal backend
        path = environ.get("PATH_INFO", "").lstrip("/")
        if environ["REQUEST_METHOD"] in {"GET", "HEAD"}:
            key = path.removeprefix("ticketshop/catalog/")
            if key != path and CATALOG_FILE.fullmatch(key):
                try:
                    response = send_from_directory(CATALOG, key, environ, max_age=0)
                except NotFound as error:
                    response = error
                return response(environ, start_response)
            if path and not path.startswith(("api/", "ticketshop/")):
                # The shop owns its pre-rendered pages and assets. The admin owns /.
                for file in (path.rstrip("/") + "/index.html", path.rstrip("/") + ".html", path):
                    try:
                        return send_from_directory(SHOP, file, environ)(environ, start_response)
                    except NotFound:
                        pass
        if backend is None:
            with lock:
                if backend is None:
                    check_database(config)
                    from main import app

                    backend = app
        return backend(environ, start_response)

    return application


def admin_password():
    from bafser import get_db_session
    from data.user import User
    from main import app

    password = getpass.getpass("New stage admin password (at least 16 characters): ")
    if len(password) < 16 or password != getpass.getpass("Repeat password: "):
        raise ValueError("Passwords must match and contain at least 16 characters")
    with app.app_context():
        session = get_db_session()
        admin = User.get_by_login("admin", db_sess=session)
        if admin is None:
            raise ValueError("The admin account is missing; run setup first")
        admin.set_password(password)
        session.commit()
    (STORAGE / ".admin-password-set").touch(mode=0o600)
    print("Stage admin password set.")


def check_health():
    from main import app

    with app.test_client() as client:
        response = client.get("/api/health")
        if response.status_code != 200 or (response.json or {}).get("status") != "ok":
            raise RuntimeError("The stage health endpoint failed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("check", "setup", "routes", "admin-password"):
        commands.add_parser(command)
    commands.add_parser("publish").add_argument("public_root", type=Path)
    commands.add_parser("worker").add_argument("arguments", nargs=argparse.REMAINDER)
    sale = commands.add_parser("sale")
    sale.add_argument("event_id", type=int)
    sale.add_argument("seller_id", type=int)
    sale.add_argument("state", nargs="?", choices=("configure", "open", "close"), default="configure")
    args = parser.parse_args()
    sys.argv[1:] = []
    if args.command == "setup":
        sys.argv.append("--setup")

    config = load_stage()
    if args.command == "routes":
        print(routes(config.deployment_env["STAGE_HOST"]), end="")
        return 0

    with (BASE / ".stage.lock").open("a") as lock:
        exclusive = args.command in {"setup", "publish", "admin-password"}
        fcntl.flock(lock, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        first_setup = args.command == "setup" and not DB_MARKER.exists()
        if args.command != "check" and not first_setup:
            require_stage_database(config)
        database = check_database(config, require_empty=first_setup)
        if args.command == "check":
            print(f"Timeweb stage: selected MySQL database {database}")
        elif args.command == "setup":
            check_health()
            check_database(config, app_started=True)
            if first_setup:
                DB_MARKER.write_text(database + "\n", encoding="utf-8")
            print(f"Setup and health OK in {database}")
        elif args.command == "admin-password":
            admin_password()
        elif args.command == "publish":
            check_health()
            publish(config, args.public_root)
        else:
            from scripts.sales_worker import main as worker

            if args.command == "sale":
                return worker(["sale", str(args.event_id), str(args.seller_id), args.state])
            return worker(args.arguments or ["run"])
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, ValueError) as error:
        sys.exit(str(error))
