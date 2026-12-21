from __future__ import annotations

from typing import TYPE_CHECKING

import os
import sys
import tempfile
from pathlib import Path

from flask.testing import FlaskClient
import pytest
from werkzeug.security import generate_password_hash

from parallel_databases import configure_parallel_databases

if TYPE_CHECKING:
    from flask import Flask
    from sqlalchemy.orm import Session


BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# Model imports during collection load bafser_config before the app fixture.
# Give that import disposable storage rather than reading production storage.
_config_storage = tempfile.TemporaryDirectory(prefix="ticketsystem-test-config-")
_previous_storage = os.environ.get("TICKETSYSTEM_STORAGE_DIR")
os.environ["TICKETSYSTEM_STORAGE_DIR"] = _config_storage.name
_previous_database_environment = {key: os.environ.get(key) for key in ("DBPATH", "TEST_MYSQL_DBPATH", "TEST_MYSQL_MIGRATION_DBPATH")}
configure_parallel_databases(os.environ)


def pytest_unconfigure():
    if _previous_storage is None:
        os.environ.pop("TICKETSYSTEM_STORAGE_DIR", None)
    else:
        os.environ["TICKETSYSTEM_STORAGE_DIR"] = _previous_storage
    _config_storage.cleanup()
    for key, value in _previous_database_environment.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value

TEST_PASSWORD_HASH = generate_password_hash(
    "admin", method="pbkdf2:sha256:1", salt_length=8
)


@pytest.fixture(scope="session")
def app(tmp_path_factory: pytest.TempPathFactory):
    """Create an isolated Flask app for SQLite or TEST_MYSQL_DBPATH."""
    test_root = tmp_path_factory.mktemp("ticketsystem")
    storage = test_root / "storage"
    storage.mkdir()

    import bafser_config

    mysql_dbpath = os.environ.get("TEST_MYSQL_DBPATH")
    dev_mode = mysql_dbpath is None
    # create_app resolves None from DEV_MODE; reset it before creating an app.
    bafser_config.allow_unsupported_for_update_clause = None
    if dev_mode:
        bafser_config.db_dev_path = str(storage / "test.db")
        bafser_config.use_alembic = False
    else:
        bafser_config.db_path = mysql_dbpath
        bafser_config.db_mysql = True
        bafser_config.use_alembic = True
    bafser_config.log_info_path = str(storage / "logs" / "info.csv")
    bafser_config.log_requests_path = str(storage / "logs" / "requests.csv")
    bafser_config.log_errors_path = str(storage / "logs" / "errors.log")
    bafser_config.log_frontend_path = str(storage / "logs" / "frontend.log")
    bafser_config.log_dashboard_path = str(storage / "logs" / "dashboard.csv")
    bafser_config.jwt_key_file_path = str(storage / "jwt.key")
    bafser_config.images_folder = str(storage / "images")
    bafser_config.blueprints_package = "blueprints"
    bafser_config.data_tables_package = "data"

    from bafser import AppConfig, create_app

    config = AppConfig(
        AUTO_SETUP=True,
        DEV_MODE=dev_mode,
        FRONTEND_FOLDER=str(test_root / "frontend"),
        HEALTH_ROUTE=True,
        BATCH_REQUESTS=True,
        MESSAGE_TO_FRONTEND="",
        # Domain tests omit CSRF headers; test_cookie_csrf covers the cookie boundary.
        JWT_COOKIE_CSRF_PROTECT=False,
        JWT_COOKIE_SECURE=False,
    )
    config.add_data_folder("FONTS_FOLDER", str(storage / "fonts"))
    config.add_secret_key_rnd("API_SECRET_KEY", str(storage / "api.key"))
    config.add_secret_key_rnd("RATE_LIMIT_SECRET_KEY", str(storage / "sales.key"))

    flask_app, run = create_app("ticketsystem_tests", config)
    assert bafser_config.allow_unsupported_for_update_clause is dev_mode
    flask_app.config.update(TESTING=True, TEST_DB_KIND="sqlite" if dev_mode else "mysql", TEST_STORAGE_ROOT=str(storage))
    run(False)

    # Normalize the initial account without production-strength password hashing;
    # password cost is not what these integration tests exercise.
    from bafser import Role, UserRole, db_session
    from bafser.data._roles import RolesBase
    from data.user import User

    session = db_session.create_session()
    Role.update_roles_permissions(session)
    admin = User.get_admin(db_sess=session)
    if admin is None:
        admin = User(login="admin", name="Админ")
        admin.password = TEST_PASSWORD_HASH
        session.add(admin)
        session.flush()
        session.add(UserRole(userId=admin.id, roleId=RolesBase.admin))
    else:
        admin.password = TEST_PASSWORD_HASH
    session.commit()
    session.close()

    yield flask_app


@pytest.fixture(autouse=True)
def clean_database(app: Flask):
    """Reset mutable data while retaining the immutable roles/permissions."""
    from bafser import db_session
    from bafser.db_session import SqlAlchemyBase

    # Each test owns fresh rows and their files. Never remove anything outside
    # the session fixture's disposable storage directory.
    storage = Path(app.config["TEST_STORAGE_ROOT"]).resolve()
    for key in ("IMAGES_FOLDER", "FONTS_FOLDER"):
        directory = Path(app.config[key]).resolve()
        assert directory.is_relative_to(storage), f"Refusing non-test storage: {directory}"
        for path in directory.iterdir():
            if path.is_file():
                path.unlink()

    session = db_session.create_session()
    engine = session.get_bind()
    session.close()

    immutable_tables = {"Operation", "Role", "Permission"}
    with engine.begin() as connection:
        for table in reversed(SqlAlchemyBase.metadata.sorted_tables):
            if table.name in immutable_tables:
                continue
            if table.name == "UserRole":
                connection.execute(table.delete().where(table.c.userId != 1))
            elif table.name == "User":
                # MySQL enforces the self-referential boss FK during a bulk
                # delete even when both parent and child match the statement.
                connection.execute(
                    table.update().where(table.c.id != 1).values(bossId=None)
                )
                connection.execute(table.delete().where(table.c.id != 1))
                connection.execute(
                    table.update()
                    .where(table.c.id == 1)
                    .values(
                        deleted=False,
                        login="admin",
                        name="Админ",
                        password=TEST_PASSWORD_HASH,
                    )
                )
            else:
                connection.execute(table.delete())
        if engine.dialect.name == "mysql":
            for table in SqlAlchemyBase.metadata.sorted_tables:
                if table.name not in immutable_tables and table.name not in {"User", "UserRole"}:
                    connection.exec_driver_sql(
                        "ALTER TABLE `{}` AUTO_INCREMENT = 1".format(table.name)
                    )
    yield


@pytest.fixture
def client(app: Flask) -> FlaskClient:
    return app.test_client()


@pytest.fixture
def db_session():
    from bafser import db_session

    session = db_session.create_session()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def admin(db_session: Session):
    from data.user import User

    return User.get_admin(db_sess=db_session)


@pytest.fixture
def logged_in_admin(client: FlaskClient) -> FlaskClient:
    response = client.post("/api/auth", json={"login": "admin", "password": "admin"})
    assert response.status_code == 200
    return client


@pytest.fixture
def user_factory(db_session: Session):
    from bafser import UserRole
    from data.user import User

    def create(login: str, name: str, role: int, boss_id: int | None = None, password: str = "password"):
        user = User(
            login=login,
            name=name,
            bossId=boss_id,
        )
        user.password = generate_password_hash(
            password, method="pbkdf2:sha256:1", salt_length=8
        )
        db_session.add(user)
        db_session.flush()
        db_session.add(UserRole(userId=user.id, roleId=role))
        db_session.commit()
        return user

    return create


@pytest.fixture
def login(client: FlaskClient):
    def perform(username: str, password: str = "password"):
        response = client.post(
            "/api/auth", json={"login": username, "password": password}
        )
        assert response.status_code == 200
        return client

    return perform
