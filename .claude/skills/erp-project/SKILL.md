---
name: erp-project
description: Работа с демонстрационным репозиторием ChitaBrita ERP — мини-ERP сети пекарен. Использовать при задачах по коду, миграциям, тестам, локальному запуску, README и публикации демо.
---

# ChitaBrita ERP — демо

## Назначение

Демонстрационный срез мини-ERP: номенклатура, продажная цена с историей,
аудит и очередь исходящих изменений. Живой Эвотор, остатки, продажи, выпуск и
заявка не реализованы. Все данные синтетические.

## Первое чтение

1. `README.md` — что работает, как запустить, чего нет.
2. `docs/ARCHITECTURE.md` — слои, схемы, поток карточки.
3. `docs/slice_local_acceptance.md` — что именно проверялось в первом срезе.
4. `pyproject.toml` и `.github/workflows/ci.yml` — зависимости и проверки.

Основной production-репозиторий в демо не входит. Не ищи его файлы и не
переноси из него данные.

## Структура

```text
.
├── README.md
├── pyproject.toml, uv.lock, alembic.ini
├── src/chitabrita_erp/     приложение
├── migrations/versions/    миграции 0001–0015
├── tests/                  unit, integration
├── ops/                    docker-compose, Dockerfile, egress, scripts
├── demo/                   синтетические данные, показ состояния, скриншоты
├── docs/                   архитектура и протокол Local
├── images/                 скриншоты для README
└── .claude/skills/erp-project/
```

## Локальный запуск

Из корня репозитория:

```bash
cp ops/.env.example ops/.env
docker compose -f ops/docker-compose.yml build dev
docker compose -f ops/docker-compose.yml up -d db egress
docker compose -f ops/docker-compose.yml run --rm dev python -m ops.scripts.provision_roles
docker compose -f ops/docker-compose.yml run --rm dev alembic upgrade head
docker compose -f ops/docker-compose.yml run --rm dev python -m demo.seed_demo
docker compose -f ops/docker-compose.yml up -d demo worker
```

Приложение: `http://127.0.0.1:8000`. Порт публикуется только на localhost.
Демо-вход: `demo` / `DemoPass123!`.

Тесты и проверки:

```bash
docker compose -f ops/docker-compose.yml run --rm dev pytest -q
docker compose -f ops/docker-compose.yml run --rm dev ruff check .
docker compose -f ops/docker-compose.yml run --rm dev mypy src
```

Интеграционные тесты идут только в контейнере с PostgreSQL.

## Как вносить изменения

1. Прочитать задачу и не расширять её самостоятельно.
2. Составить план: файлы, миграции, тесты, проверки.
3. Менять только в своей рабочей папке; один файл — один писатель.
4. Бизнес-логику записи держать в PostgreSQL: приложение работает ролью
   `app_api` и не пишет в таблицы напрямую.
5. Сохранять инварианты: атомарность карточки, цены, аудита и очереди;
   идемпотентность формы; `expected_version`; одна действующая цена на
   товар, точку и канал; неизменяемый аудит.
6. Новые миграции — с рабочим `upgrade` и `downgrade`; проверять
   `upgrade → downgrade base → upgrade`.
7. Не отключать проверки ради зелёного результата.

## Проверки

```bash
ruff check .
mypy src
docker compose -f ops/docker-compose.yml run --rm dev pytest -q
gitleaks detect --source . --redact
```

`gitleaks` версии 8.21.2, конфигурация — `.gitleaks.toml`. Точный набор CI:
lint, types, tests, migrations, restore, secrets. Deploy в демо нет.

## Типичные ошибки

- Не заданы переменные в `ops/.env` — `docker compose` завершается с ошибкой.
- На Windows-хосте `python` — заглушка Microsoft Store; запускать в контейнере.
- Порт не открывается: сервис `demo` должен быть запущен через `up -d demo`.
- Страница `/status` показывает устаревший heartbeat или копию без
  подтверждения — проверить worker и восстановление.
- `gitleaks` без версии может отличаться от CI; использовать 8.21.2.

## README и скриншоты

При изменении поведения обновлять `README.md`: назначение, состояние,
границы, запуск, проверка. Скриншоты — в `images/`, вставка через
`![Описание](images/имя.png)`. Ссылку на репозиторий проверять без авторизации.

## Публикация

- Демо-репозиторий отдельный, с синтетическими данными. История production-
  репозитория не переносится.
- Публичная видимость включается только после чистого `gitleaks`, зелёных
  тестов и ручной проверки диффа.
- Боевой Deploy и ключи в демо-репозиторий не входят; установка демо на VPS
  выполняется отдельными скриптами `deploy/vps_step*.sh`.
- Демо на боевом VPS — только по отдельному решению владельца. Текущее
  временное развёртывание `https://demo.chitabrita.ru` выполнено по такому
  решению.

## Запрещено

- Публиковать секреты, ключи, пароли, адреса сервера, реальные данные,
  каталог, рецептуры, финансы.
- Писать в таблицы напрямую от `app_api`, ослаблять права, менять
  `SECURITY DEFINER` без ревью.
- Удалять данные, делать `git reset --hard`, `git clean`, force push,
  отключать хуки.
- Выдавать mock-адаптер за рабочую интеграцию с Эвотором.

## Формат отчёта

В конце задачи сообщить: что изменено и в каких файлах; какие проверки
запущены и с каким результатом; что осталось незакрытым; какие риски и
решения требуют владельца.
