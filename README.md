# ChitaBrita ERP — демонстрационный срез

![CI](https://github.com/aberesnev74/chitabrita-erp-demo/actions/workflows/ci.yml/badge.svg)

Демонстрационная копия первого вертикального среза мини-ERP сети мини-пекарен.
Показывает один законченный сценарий: карточка товара, продажная цена с
историей, аудит и очередь исходящих изменений.

Это **не** боевая система и **не** весь ERP. Живой записи в Эвотор, остатков,
продаж, выпуска и заявки здесь нет. Все данные синтетические.

## Онлайн-демо

- Адрес: **https://demo.chitabrita.ru**
- Вход: `demo` / `DemoPass123!`

Демо работает на отдельном PostgreSQL-кластере и отдельной службе, боевой
ERP и сайты не затрагивает. Данные синтетические и сбрасываются скриптом
`demo/seed_demo.py`.

## Что работает

- Вход и роли `manager` / `owner`.
- Список номенклатуры, поиск и фильтры.
- Создание и редактирование карточки.
- Продажная цена с историей: новая цена закрывает прежнюю датой.
- Аудит: кто, когда и что изменил.
- Очередь исходящих изменений в mock-режиме: строка создаётся, но в Эвотор
  ничего не отправляется.
- Страница состояния: база, heartbeat worker, последняя копия.
- Health: `/health/live`, `/health/ready`.

## Скриншоты

![Вход](images/01-login.png)

![Список номенклатуры](images/02-catalog.png)

![Новая карточка](images/03-create.png)

![Карточка после сохранения](images/04-card.png)

![Изменение цены](images/05-price.png)

![Страница состояния](images/06-status.png)

<img src="images/07-catalog-mobile.png" alt="Каталог на телефоне" width="320">

Скриншот состояния снят после локальной проверки копии
`bash ops/scripts/backup_check.sh`; в свежем клоне до этой команды копия
будет «не подтверждена».

## Быстрый старт

Нужны Docker и Docker Compose. Все команды — из корня репозитория.

```bash
cp ops/.env.example ops/.env
docker compose -f ops/docker-compose.yml build dev
docker compose -f ops/docker-compose.yml up -d db egress
docker compose -f ops/docker-compose.yml run --rm dev python -m ops.scripts.provision_roles
docker compose -f ops/docker-compose.yml run --rm dev alembic upgrade head
docker compose -f ops/docker-compose.yml run --rm dev python -m demo.seed_demo
docker compose -f ops/docker-compose.yml up -d demo worker
```

Открыть `http://127.0.0.1:8000`. Остановить: `docker compose -f ops/docker-compose.yml down`.

Демо-вход: `demo` / `DemoPass123!`.

Порт публикуется только на `127.0.0.1`; наружу контур не открывается.
Значения в `ops/.env.example` — демонстрационные, не для боевого использования.

## Демо-сценарий на 5 минут

1. Войти демо-пользователем.
2. Открыть «Каталог», показать поиск и 12 стартовых синтетических карточек.
   Карточки, созданные во время просмотра, сохраняются в локальной базе.
3. Создать карточку: название, группа, единица, цена, закупочная цена.
4. Сохранить и показать карточку в списке.
5. Открыть «Изменить цену», установить новую; показать, что прежняя цена
   закрыта датой, а история сохранена.
6. Открыть `/status`: база, worker, копия.
7. Показать аудит и очередь командой:

```bash
docker compose -f ops/docker-compose.yml run --rm dev python -m demo.show_state
```

## Устройство

```text
Браузер → FastAPI → PostgreSQL
                     ├── core.catalog_items
                     ├── pricing.sale_prices
                     ├── audit.change_log
                     └── integration.outbox
```

- Python 3.12, FastAPI, SQLAlchemy 2, Alembic, PostgreSQL 16, Jinja2.
- Приложение работает ролью `app_api` и не пишет в таблицы напрямую.
- Запись идёт через `core.save_catalog_change` одной транзакцией.
- 15 миграций; откат на заполненной базе запрещён.
- Docker Compose: `db`, `egress`, `dev`.
- Подробнее — [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

## Тесты и проверки

```bash
docker compose -f ops/docker-compose.yml run --rm dev pytest -q
docker compose -f ops/docker-compose.yml run --rm dev ruff check .
docker compose -f ops/docker-compose.yml run --rm dev mypy src
```

CI в `.github/workflows/ci.yml`: lint, types, tests, migrations, restore,
secrets (gitleaks). Боевой Deploy в демо не входит. Текущий прогон:
[Actions](https://github.com/aberesnev74/chitabrita-erp-demo/actions).

## Ограничения демо

- Эвотор не подключён: используется mock-адаптер без сетевых вызовов.
- Остатков, продаж, выпуска, приёмки, списания, инвентаризации и заявки нет.
- Реальный каталог, рецептуры и финансы не переносились.
- Внешние резервные копии и мониторинг не входят.
- Данные создаются скриптом `demo/seed_demo.py` и предназначены только для
  показа.

## Происхождение

Это очищенная копия первого среза. Основной репозиторий с полной историей,
боевыми сценариями и закрытой частью остаётся приватным и в демо не входит.
