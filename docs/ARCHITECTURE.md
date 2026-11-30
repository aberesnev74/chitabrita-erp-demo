# Устройство демо

Демонстрационная копия первого среза ChitaBrita ERP. Это не боевая система:
живой записи в Эвотор, остатков, продаж и выпуска здесь нет.

## Слои

```text
Браузер
  │ HTTPS/HTTP
  ▼
FastAPI: auth, catalog, pricing, status
  │  одна транзакция
  ▼
PostgreSQL: core.save_catalog_change
  ├── core.catalog_items
  ├── pricing.sale_prices
  ├── audit.change_log
  └── integration.outbox
```

- `src/chitabrita_erp/auth` — вход, сессии, CSRF, роли.
- `src/chitabrita_erp/catalog` — список, создание и правка карточки.
- `src/chitabrita_erp/pricing` — продажная цена и история.
- `src/chitabrita_erp/integration` — интерфейс адаптера и mock без сети.
- `src/chitabrita_erp/worker` — heartbeat и advisory-блокировка.
- `migrations/versions` — 15 ревизий Alembic.
- `ops/` — Docker Compose, роли PostgreSQL, скрипты копии.

## Схемы

`access`, `audit`, `core`, `integration`, `inventory`, `pricing`, `production`,
`recipes`, `sales`. В демо реально используются первые шесть; остальные
созданы под будущие модули.

## Поток карточки

1. Пользователь заполняет форму.
2. Приложение работает ролью `app_api` и вызывает `core.save_catalog_change`.
3. Функция одной транзакцией пишет карточку, цену, аудит и очередь.
4. Чтение идёт через представления; прямого DML у `app_api` нет.
5. Mock-адаптер не делает сетевых вызовов. Живой Эвотор — следующий этап.

## Ограничения демо

- Данные синтетические.
- Остатки и продажи не ведутся.
- Внешняя отправка не выполняется.
- Внешние резервные копии и мониторинг не входят.
