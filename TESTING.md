# Проверка TicketSystem

Python 3.10. Зависимости: `backend/requirements-dev.txt`; frontend – `npm ci`.
Тестовые БД и storage должны быть отдельными от рабочих: тесты удаляют данные.

## Backend

Из `backend`:

```sh
python -m pytest -q
python -m pytest -q -m release_migration
python -m pytest --cov=blueprints --cov=data --cov=services --cov=integrations --cov=utils --cov-branch --cov-report=term-missing
```

Обычный запуск использует временный SQLite. Тесты current reads, блокировок и
конкурентных покупателей требуют MySQL; пропуск на SQLite не заменяет их проверку.

Из корня репозитория можно поднять отдельный одноразовый стенд:

```sh
docker compose -p ticketsystem-tests -f docker-compose.test.yml up --abort-on-container-exit --exit-code-from backend-tests
```

Для уже подготовленного тестового MySQL задайте:

```text
DBPATH=user:password@host:3306/ticketsystem_test
TEST_MYSQL_DBPATH=user:password@host:3306/ticketsystem_test
TEST_MYSQL_MIGRATION_DBPATH=user:password@host:3306/ticketsystem_migration_test
TICKETSYSTEM_STORAGE_DIR=/absolute/path/to/test-storage
```

Создание второй БД и права тестового пользователя описаны в `tests/mysql-init.sql`.
Миграционные тесты работают с ней отдельно, чтобы не уничтожить схему API-тестов.
При изменении миграций запускайте и обычные, и `release_migration` тесты.
Проверяйте переход с реально установленного релиза, сохранение старых билетов и
отказ опасного downgrade при финансовой истории.

## Параллельный запуск

По умолчанию тесты последовательны. Только на устройстве с достаточными ресурсами:

```sh
python -m pytest -q -n 8 --dist=loadfile
```

Каждый процесс получает свой временный storage и SQLite. Для MySQL дополнительно
задайте `TICKETSYSTEM_TEST_PARALLEL_DBS=1`. Worker создаёт отдельные
`ticketsystem_test_gwN` и `ticketsystem_migration_test_gwN`; тестовому пользователю
нужны права на эти схемы. Они включены в mysql-init.sql для отдельного Compose-стенда.
Стартовые имена должны заканчиваться `_test`; миграционный guard сохраняет строгое
имя `ticketsystem_migration_test` с worker-суффиксом. Общее число соединений растёт
с числом процессов. На текущем рабочем ПК этот режим не используется.

## Frontend

```sh
cd frontend
npm run lint
npm test -- --pool=forks --maxWorkers=1
npm run build
```

Проверки форм дополняют backend-контракты. Повторных расчётов скидок и проверок
денежных инвариантов backend-ответа на frontend нет. Проверки смены пользователя,
прав и очистки приватного кеша сохраняются.

## Что проверяется

- Корзина, частичный промокод, бессрочные и похожие коды, размер заказа и лимиты мест.
- Параллельная покупка последнего места/скидочного использования на MySQL.
- Потеря ответа/COMMIT, повтор заказа и регистрации без повторного списания.
- Противоречивые и устаревшие банковские наблюдения, возврат, dispute и ручной разбор.
- Однократный выпуск комплекта, неизменяемая финансовая история и исправления имени.
- Lease, failed, повторы заданий, длительность попытки и поздний ответ старого worker.
- Настоящие PNG/MIME, шрифты и отсутствующие глифы, split-письма, неизвестный SMTP.
- Ограничения API, доступ к email, Origin/OPTIONS, rate limit, приватность ответов.
- WSGI/health, выбор релиза и окружения, общий lock cron/deploy, откат без изменения данных.

`test_sales_end_to_end.py` проводит HTTP-заказ через воркер, выпуск и доставку с
имитацией банка и SMTP. Это backend E2E, не браузерная проверка публичного сайта.

## Браузерная проверка интеграции

[scripts/e2e/README.md](../scripts/e2e/README.md) описывает отдельный одноразовый
стенд с собранными frontend, настоящими HTTP/backend/MySQL и сетевыми банк/SMTP
peers. E1 проверяет админку, E2 — checkout indiecon через worker, PNG и MIME.
В браузере не подменяются fetch, авторизация или ответы API.

Из корня TicketSystem:

```sh
bash scripts/e2e/run.sh admin --smoke
bash scripts/e2e/run.sh all
```

Для `all` нужен соседний checkout indiecon. E1 smoke включён в обязательный CI
gate; полный E2 запускается отдельно. Артефакты сохраняются вне репозиториев,
контейнеры и тома своего уникального project автоматически удаляются.

Отдельная внешняя приёмка проверит тестовый профиль Альфа-Банка, фискализацию,
окончательное закрытие неоплаты, SMTP Timeweb, QR на сканере и cron/mod_wsgi.
Локальные имитаторы эти свойства провайдера не подтверждают.
