# Тестовый стенд на Timeweb

У стенда свой HTTPS-домен и БД. Домен привязан к тому же `public_html`, что и рабочая админка. В примерах приватная папка стенда — `~/ticketsystem-stage`. Все команды, кроме отмеченных PowerShell, выполняются по SSH.

## Собрать ZIP

В PowerShell из корня TicketSystem выполните команду ниже. Нужны Git, Node.js 22 или 24 и соседний репозиторий `indiecon`. Скрипт берёт **последние коммиты** обоих проектов, собирает админку и печатает путь к архиву. Версии записаны в `REVISIONS.txt`.

```powershell
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\scripts\timeweb-stage\package.ps1
```

При необходимости передайте `-Shop` (путь к витрине), `-AdminBuild` (папка готовой админки этого коммита) или `-BafserWheel` (неопубликованный пакет). Загрузите `ticketsystem-timeweb-stage.zip` в домашнюю папку.

## Обновить стенд

Для нового стенда начните с [первой установки](#первая-установка).

Сохраните копию тестовой БД, папки стенда и `~/public_html/.htaccess` вне сайта. Закройте меню и приостановите cron стенда. Команда `touch` отключает старый вход WSGI. При ошибке остановитесь.

```bash
cd ~/ticketsystem-stage
touch stage.env
backup="before-$(date +%Y%m%d-%H%M%S)"
mkdir -m 700 "$backup"
mv release venv "$backup/"
if [ -d wheels ]; then mv wheels "$backup/"; fi
unzip -oq ~/ticketsystem-timeweb-stage.zip
VIRTUALENV_PYZ="$HOME/ticketsystem/virtualenv.pyz" bash stage.sh prepare
bash stage.sh check
bash stage.sh setup
bash stage.sh publish ~/public_html
install -m 644 stage.htaccess ~/public_html/.htaccess
```

`publish` создаёт полный `stage.htaccess` для обоих доменов. Команда `install` заменяет им общий `.htaccess`. Проверьте оба домена, при необходимости обновите витрину и верните cron. Настройки и данные сохраняются.

## Первая установка

1. Создайте пустую MySQL-базу с отдельным пользователем. Подготовьте папку и окружение.

```bash
mkdir -m 700 ~/ticketsystem-stage
cd ~/ticketsystem-stage
unzip -q ~/ticketsystem-timeweb-stage.zip
bash stage.sh prepare
nano stage.env
```

Если нет `ensurepip`, используйте `VIRTUALENV_PYZ="$HOME/ticketsystem/virtualenv.pyz" bash stage.sh prepare`.

2. Заполните `stage.env`. В `STAGE_HOST` укажите тестовый домен без схемы и пути. В `STAGE_DB_NAME` укажите имя отдельной тестовой БД. Логин и имя базы в `DBPATH` должны совпадать с ним. Закодируйте пароль для URL. Первый `setup` требует пустую базу. При обновлении сохраните папку `storage`, в ней записано имя базы стенда.

   Для проверки продаж заполните профиль продавца, Альфа UAT и SMTP по шаблону и задайте `TICKETSYSTEM_SALES_ENABLED=1`. **Письма настоящие и уходят на любые адреса, введённые покупателями.** Для тестовых заказов указывайте свои адреса.

3. Сохраните копию `~/public_html/.htaccess` вне сайта. До запуска `setup` сверьте имя тестовой БД в ответе `check`. Перед установкой `stage.htaccess` проверьте тестовый домен.

```bash
bash stage.sh check
bash stage.sh setup
bash stage.sh admin-password
bash stage.sh publish ~/public_html
install -m 644 stage.htaccess ~/public_html/.htaccess
```

4. Проверьте `/api/health` на обоих доменах. Полоса «Тестовая среда» должна появиться только на стенде. При изменении `stage.env` повторите `publish` и `install`. Посмотреть конфигурацию можно командой `bash stage.sh routes`.

## Проверить покупку

1. Создайте тестовое мероприятие у продавца из `stage.env`. Запустите `bash stage.sh worker manage`. Нажмите `П`, подключите мероприятие и запишите `eventId` и `saleKey`. В админке укажите цены и отметьте «Разрешить онлайн-покупку». В меню нажмите `+`, проверьте публикацию каталога и выйдите из меню.
2. Распакуйте тот же ZIP на компьютере. В PowerShell из папки распакованного комплекта соберите витрину со своими значениями.

```powershell
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\build-checkout.ps1 `
    -StageHost stage.example.invalid -EventId 7 -SaleKey aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
```

3. Загрузите `checkout.zip` в `~/ticketsystem-stage` и выполните команды ниже. При обновлении предварительно переименуйте папку `shop`.

```bash
cd ~/ticketsystem-stage
unzip -q checkout.zip -d shop
```

4. Проверьте `/tickets` и `/tickets/result`. Откройте продажу через `П`. В панели Timeweb настройте отдельное задание раз в минуту с абсолютным путём.

```bash
/bin/bash /home/ACCOUNT/ticketsystem-stage/stage.sh worker run
```

5. Оплатите заказ тестовой картой. Сверьте номер заказа, письмо, QR и скачанный PNG. При выборе другого билета браузер запрашивает только PNG. Если есть ошибка, проверьте заказ в `manage` и журнал `storage/logs/log_errors.log`.

## Отключить стенд

Приостановите продажу через `П`. Оставьте cron до завершения заказов и очистки PNG через сутки. Прямые ссылки работают на общем web-корне до удаления файлов. Проверьте `~/public_html/ticketshop/catalog/tickets/`. Отключите cron и отвяжите тестовый домен. В папке стенда выполните `install -m 644 timeweb-admin.htaccess ~/public_html/.htaccess`. Удалите файлы стенда `stage-*.wsgi` из `public_html` и проверьте рабочую админку.
