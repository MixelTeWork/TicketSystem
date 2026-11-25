# Backend tests

The supported interpreter is Python 3.10.
Use the project environment (`backend/.venv`), with the pinned requirements.

## SQLite suite

From `backend`:

```text
.venv/Scripts/python.exe -m pip install -r requirements-dev.txt
.venv/Scripts/python.exe -m pytest -q
```

Coverage:

```text
.venv/Scripts/python.exe -m pytest --cov=blueprints --cov=data --cov=utils --cov-branch --cov-report=term-missing --cov-fail-under=90
```

Tests create their database, keys, logs, images and fonts under pytest's temporary directory. They do not use `storage/db/dev.db`.
Collection also selects disposable config storage before importing project models.
Startup tests use their own subprocess environment and never load a real `.env`.

`tests/integration/test_relationship_loading.py` checks cold-session query
counts and ORM load events. Plain ticket/day/variant queries must not load
relationships; display serialization must not issue extra SQL or load staff
permissions/design data. Statistics must aggregate in SQL without loading
Ticket/TicketCheckin instances, preserving distinct-ticket and daily counts,
deleted catalog entries and historical checkins after period shortening.
Catalog, user and full event lists are also checked for bounded query counts.


## MySQL suite

The repository root contains `docker-compose.test.yml`. It starts an ephemeral MySQL 8 instance, upgrades an empty database to the latest Alembic revision through the `bafser` CLI, and runs the portable suite plus MySQL locking tests.

Use a separately authorized disposable environment. In the current workspace Docker
is available through WSL; the previously stopped manual stand and its persistent
volumes must not be used for these tests. The Compose project supports an isolated
project name:

```text
docker compose -p ticketsystem-tests -f docker-compose.test.yml up --abort-on-container-exit --exit-code-from backend-tests
```

To run pytest against an already available isolated MySQL database, set both variables to the same connection path without a URL scheme:

```text
DBPATH=user:password@host:3306/database
TEST_MYSQL_DBPATH=user:password@host:3306/database
TICKETSYSTEM_STORAGE_DIR=/absolute/path/to/disposable/test-storage
```

Never point these variables at production. The suite deletes test data between cases.
The storage directory must exist before running the production Alembic CLI. Do not
reuse production keys or copy a real `.env` into a test image.

## Historical migration checks before release

CI verifies creation of the current schema from an empty MySQL database and runs
the backend suite with `-m "not release_migration"`. Historical UTC, multiday and
calendar-date migration tests are marked `release_migration` and run separately
before releases that change migrations. The default local/Compose full suite
still includes them.

From `backend`, select them explicitly:

```text
.venv/Scripts/python.exe -m pytest -m release_migration -q
```

For MySQL, also set `TEST_MYSQL_MIGRATION_DBPATH` to a separate database named
`ticketsystem_migration_test`. Create it and grant the test user access using
`tests/mysql-init.sql`; the isolated test Compose project already does this.
These tests drop tables and reconstruct historical schemas, so their database
must differ from `TEST_MYSQL_DBPATH`. They check representative old data and do
not replace rehearsal on a copy of the real database.

Online sales add `test_sales_migration.py`: occupied old tickets and scanner fields,
empty downgrade/re-upgrade, and refusal before DDL when financial rows or system
ticket authors exist. These checks run on both SQLite and the separate MySQL
migration database. `test_sales_concurrency.py` additionally proves equivalent promo
claims and current usage reads under an old MySQL REPEATABLE READ snapshot.
MySQL CHECK error3819 can be classified as OperationalError by the driver; financial
tests accept that specific code, never arbitrary connection or SQL errors.

Guest sales tests are split by behavior: `test_sales_commands.py` covers atomic
reservations, immutable retries, partial discounts and uncertain COMMIT recovery;
`test_reservation_concurrency.py` requires MySQL and proves last-place/last-promo
and old-snapshot replay behavior. `test_sales_capacity.py` checks manual warnings
and structural edits. Catalog tests include publication failures and paused older
publishers; `test_catalog_publication_transaction.py` exercises outer commits,
savepoints, rollback and connection release. Job tests cover lease fencing and
producer generations; `test_sales_jobs_migration.py` uses the fenced migration DB
and explicitly targets its historical `JOBS_REVISION`, not the latest schema head.
HTTP/DTO tests check guest cookies, Origin, rate limits and absence of secrets in
submitted-value errors. No test sends real bank requests or email.

## Проверки оплаты и выдачи

Этап 4 находится в работе; этот список описывает назначение тестов, а не результат
полного прогона или завершённого критического ревью.

- `tests/unit/test_alfa_gateway.py` проверяет r-REST wire contract через transport doubles:
  итоговую корзину, явные fiscal/expiry настройки, запрет регистрации по умолчанию,
  semantic fingerprint, TLS/no redirects/no proxy, origin/mdOrder binding, ограничение
  ответа и Content-Length, строгий JSON и точные финансовые поля. REST lookup использует
  orderNumber, неподтверждённое закрытие не выводится из timeout/decline/not_found.
- `tests/integration/test_order_payments.py` проверяет intent и dispatch commits до
  банковского вызова, тот же/другой requestId, потерю ответа и подтверждения COMMIT,
  отсутствие повторной регистрации, профиль, identities/сумму/валюту, монотонные факты,
  частичную/позднюю оплату, возвраты, доверенные ссылки и безопасный финансовый аудит.
  HTTP-пробы покрывают Bearer/Origin, 200/202, приватность и запрет отсутствующего gateway
  или fake вне TESTING.
- `tests/integration/test_payment_notifications.py` проверяет нормализованную недоверенную
  подсказку: одинаковый 202 для известного/неизвестного ID, durable enqueue только известного,
  объединение повторов, отсутствие bank IO и финансовых изменений, лимиты тела/rate,
  ошибки 415/400/413/429 и отсутствие body/PII в ответах и request logs.
- `tests/integration/test_order_fulfillment.py` проверяет атомарный полный комплект,
  сохранённую услугу при архивировании/изменении будущих продаж, проверенный paid без
  возврата, ручной разбор противоречий, rollback билетов/аудита/outbox, replay с удалёнными
  билетами и восстановление неизвестного COMMIT. MySQL-сценарии проверяют двух issuer
  и актуальные факты при старом REPEATABLE READ snapshot.
- `tests/mysql/test_payment_concurrency.py` требует настоящий MySQL: параллельный старт
  с одинаковым/разным ключом, истечение брони во время register, current reads и возможность
  взять Event lock независимой Session во время register/status. SQLite не заменяет эти
  проверки и помечает их пропущенными.
- `tests/integration/test_payment_dispatch_migration.py` входит в `release_migration`
  и на SQLite/отдельном MySQL migration DB проверяет empty/legacy/new_intent, сохранение
  прежних данных, nullable metadata, уникальность, повторный upgrade, безопасный пустой/
  legacy downgrade и отказ до DDL при использованной dispatch history.

`tests/fake_bank.py` — только локальная имитация с управляемыми ответами, hooks и счётчиками;
она не подключается к банковскому контуру. Не загружайте реальные credentials или `.env`.
Ни локальные transport doubles, ни эти сценарии не подтверждают реальный merchant,
r-callback/signature, кассу/чеки, expiry timezone/окончательное закрытие и восстановление
потерянной ссылки; это внешняя квалификация этапа 7. Production gateway остаётся выключенным.
Worker, PNG/SMTP, интерфейсы, публичный сайт и Timeweb/deploy проверяются на следующих этапах.
