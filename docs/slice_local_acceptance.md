# Локальная приёмка первого бизнес-среза

Дата: 2026-11-25.
Ветка: `r0-slice-local`. База протокола — коммит `60bed16`; дополнение
(HTTP-замер, скрипт, матрица критериев) — `d9ba4a0`; четыре исправления по
замечаниям владельца — `8e5b008`…`6d926df`; протокол и скрипт замера обновлены
в `cc64c9b` и `9ab4e57`; решение владельца и уточнение границы — `44b94bf`
и `c7079c1`. Числа проверок сняты на `6d926df` и подтверждены
повторно на рабочем HEAD `9ab4e57`. Merge, push, VPS, Эвотор и GitHub не
использовались.

## Область

Локальный контур ERP: создание и правка карточки каталога, цена, аудит и
mock-outbox первого бизнес-среза. Внешняя отправка подменена `MockEvotorAdapter`,
сетевого выхода нет; живой записи в Эвотор нет.

Проверялось:

- полный набор тестов в контейнере `dev` и на хосте;
- `ruff` и `mypy`;
- миграции `upgrade head → downgrade base → upgrade head` на `chitabrita_test`;
- локальная копия и восстановление `ops/scripts/backup_check.sh`;
- время сохранения через сервисный путь и через HTTP-интерфейс приложения.

Не проверялось и в область не входит: VPS, боевая база, внешние копии, K3a/K3b,
живая запись в Эвотор, Deploy, браузерный рендеринг и сетевая задержка.

Основание: проект `docs/erp_first_slice_design_2026-11-24.md` (редакция 7,
§11.1), план `docs/erp_first_slice_local_plan_2026-11-24.md` (Task 9), решения
D-51, D-52 и D-53.

## Окружение

| Компонент | Значение | Как получено |
|---|---|---|
| Хост | Windows 11 Home Single Language 10.0.26200, Git Bash | сведения среды |
| Python на хосте | 3.14.6 | `py -3 --version` |
| Docker | 29.9.3 | `docker version` |
| Контейнер `dev` | Python 3.12.16, Debian bookworm | `python -c "import sys; print(sys.version)"` |
| База тестов | PostgreSQL 16, база `chitabrita_test` | сервис `db`, `ops/docker-compose.yml` |
| База восстановления | `chitabrita_restore` | `src/chitabrita_erp/db.py` |
| Подключение записи | роль `app_api` | `DATABASE_URL_APP_API` из `ops/.env` |
| Подключение миграций | роль `erp_migrator` | `MIGRATION_DATABASE_URL` из `ops/.env` |
| Подключение копии | административная роль `erp_dev` | `BACKUP_ADMIN_DATABASE_URL` из `ops/.env` |

Команды в контейнере выполнялись как
`docker compose -f ops/docker-compose.yml run -T --rm dev <команда>`.
Пароли и строки подключения в протокол не переносились: они приходят только из
окружения.

## Результаты тестов

| Прогон | passed | skipped | failed | errors | Итог |
|---|---|---|---|---|---|
| Контейнер: `python -m pytest -q` | 827 | 0 | 0 | 0 | `827 passed, 1 warning in 326.66s (0:05:26)` |
| Хост: `PYTHONPATH=src py -3 -m pytest tests -q -k "not integration"` с dummy-переменными окружения | 562 | 35 | 0 | 0 | `562 passed, 35 skipped, 230 deselected in 141.82s (0:02:21)` |
| Приёмка (хост): `pytest tests/test_slice_acceptance.py -q` | 8 | 0 | 0 | 0 | `8 passed in 0.64s` |
| `ruff check src tests migrations` (0.17.5 контейнер, 0.17.6 хост) | — | — | — | — | `All checks passed!`, код 0 |
| `mypy src` (2.4.1, контейнер и хост) | — | — | — | — | `Success: no issues found in 34 source files`, код 0 |

В контейнере собрано 827 тестов, все прошли. Числа сняты повторным полным
прогоном на `6d926df`; повторные прогоны на `cc64c9b` и `9ab4e57` (протокол и
скрипт замера, код не менялся) дали тот же результат: `827 passed, 1 warning`
(`421.66s` и `480.08s`). Прежний провал теста certbot-шаблона устранён
исправлением `8e5b008`: шаблон и заполненный протокол теперь проверяются
раздельно.

На хосте команда включает `PYTHONPATH=src`: без него
`tests/test_entrypoint.py::test_import_does_not_start_server` не находит пакет
в подпроцессе. Для полного зелёного прогона заданы несекретные dummy-значения
`DATABASE_URL_APP_ACCESS`, `DATABASE_URL_APP_AUDIT` и `SESSION_SECRET`
достаточной длины; с ними 0 ошибок. 230 deselected — интеграционные тесты,
они идут только в контейнере. Пропуски на хосте платформенные (Linux, bash,
символьные ссылки, псевдотерминал).

Сводка `passed`/`skipped`/`failed`/`errors` снята с фактического вывода pytest;
числа не переносились из предыдущих отчётов.

## Миграции

Прогон на `chitabrita_test` под ролью `erp_migrator`, 15 ревизий `0001`–`0015`:

1. `alembic -c alembic.ini heads` → `0015 (head)`.
2. `alembic -c alembic.ini downgrade base` — без ошибок.
3. `alembic -c alembic.ini upgrade head` — без ошибок; `alembic current` →
   `0015 (head)`.

Цикл выполнен на тестовой базе после исправлений; миграции `0005`–`0015`
не изменялись задним числом. Боевая база, VPS и внешние копии не затрагивались.

## Восстановление

Выполнено в контейнере `dev`:

```bash
bash ops/scripts/backup_check.sh
```

Результат: `RESTORE_OK`, код возврата 0.
Копия: `var/backups/chitabrita_test_2026-11-25T12-15-49Z.dump`.

Что проверялось по логике самого скрипта:

- скрипт сначала применяет `alembic upgrade head` к `chitabrita_test`;
- снимает копию `pg_dump --format=custom` и восстанавливает её в отдельную базу
  `chitabrita_restore` в том же контейнере `db`;
- сравнивает наборы схем и таблиц, число строк по таблицам, контрольную запись
  `audit.backup_control` (маркер `r0-local-control`) и **хеш канонического
  содержимого каждой таблицы** (SHA-256 по строкам, сериализованным
  `row_to_json`, с фиксированными настройками сессии и сортировкой по
  `COLLATE "C"`).

Отдельно проверена запись статуса `var/backups/last_backup.json`:

- негативные тесты `tests/integration/test_backup_restore.py`
  (`test_script_prints_failed_when_database_unreachable`,
  `test_script_prints_failed_on_settings_error`) оставляют в файле
  `RESTORE_FAILED` — так и было после их прогона;
- финальный `backup_check.sh` перезаписал файл на `RESTORE_OK`.

Файл `last_backup.json` в Git не входит (`.gitignore`). Это локальная проверка:
боевой VPS, внешнее хранилище и расписание копий не использовались. Внешние
копии отложены решениями D-51 и D-52.

## Время сохранения

Воспроизводимый замер. Предусловие — база на актуальной схеме: после полного
набора тестов `chitabrita_test` может остаться на `base`, и скрипт упадёт
`UndefinedTable: core.points`. Сначала:

```bash
docker compose -f ops/docker-compose.yml run -T --rm dev \
  alembic -c alembic.ini upgrade head
```

Затем:

```bash
docker compose -f ops/docker-compose.yml run -T --rm dev \
  /opt/venv/bin/python -m ops.scripts.measure_slice_save
```

Скрипт `ops/scripts/measure_slice_save.py` выполняет оба замера на
`chitabrita_test`, печатает по 20 значений и сводку, удаляет тестовые строки и
журнал ключей действий, возвращает код 1, если p95 больше 2000 мс. Скрипт
отказывается работать с любой базой, кроме `chitabrita_test`.

Методика:

- 3 разогревающих сохранения в каждом замере не входят в выборку;
- 20 замеренных сохранений подряд: 7 созданий, 7 правок одной карточки,
  6 смен цены;
- время каждого вызова — `time.perf_counter_ns()`;
- p95 — метод ближайшего ранга: 19-е значение из 20 отсортированных;
- в пути нет вызовов ИИ-агентов, `check_all` и сетевых запросов.

Первый замер — сервисный путь, движок `app_api`, вызовы `create_catalog_item`,
`update_catalog_item`, `append_price`. Значения, мс:

- создание: 40,438; 31,201; 33,189; 42,080; 25,399; 23,071; 20,274;
- правка: 25,072; 23,959; 28,523; 21,754; 28,296; 21,174; 26,982;
- цена: 20,118; 26,065; 18,807; 27,349; 518,590; 76,712.

Сводка: `p95 = 76,712 мс`, медиана 26,523, минимум 18,807, максимум 518,590,
среднее 53,953. Один выброс — 518,590 мс на цене № 5; причина не установлена,
на p95 он не влияет (19-е значение из 20).

Второй замер — HTTP-интерфейс: FastAPI `TestClient` (в процессе, без реального
сокета), вход менеджером через `POST /login`, действующая сессия и CSRF,
запросы `POST /catalog`, `POST /catalog/{cat}` и `POST /catalog/{cat}/price`.
Формы правки и цены требуют одноразовый `form_key`: скрипт открывает страницу,
читает ключ и отправляет его, как браузер. Измеряется путь маршрута, проверки
сессии и роли, разбор формы, запись через сервис и редирект; браузерный
рендеринг и сетевая задержка не входят. Значения, мс:

- создание: 40,667; 43,321; 66,047; 41,233; 66,363; 141,801; 176,810;
- правка: 83,489; 53,542; 42,463; 57,345; 54,746; 42,709; 37,686;
- цена: 35,000; 36,539; 64,645; 49,616; 51,581; 38,594.

Сводка: `p95 = 141,801 мс`, медиана 50,598, минимум 35,000, максимум 176,810,
среднее 61,210.

Порог §11.1.1 — 2000 мс. Оба p95 ниже порога; для интерфейса запас примерно в
14 раз. Числа — один прогон 2026-11-25 на итоговом HEAD; повторный запуск
скрипта печатает свои значения.

## Критерии §11.1.1–11.1.10 → доказательство

| Критерий | Статус | Доказательство |
|---|---|---|
| 11.1.1. Карточка создаётся через интерфейс; p95 ≤ 2 с на 20 сохранениях | Подтверждено | `ops/scripts/measure_slice_save.py`, HTTP-замер: `p95 = 141,801 мс`; `tests/test_slice_acceptance.py::test_protocol_p95_is_within_threshold` |
| 11.1.2. Карточка, цена, аудит и outbox атомарны; ошибка откатывает всё; вызов один; `UPDATE`/`DELETE` аудита запрещён | Подтверждено | `tests/integration/test_slice_functions.py::test_orchestrator_writes_four_schemas_atomically`, `::test_orchestrator_rolls_back_on_forced_failure`; `tests/test_catalog_create.py::test_create_calls_orchestrator_with_full_payload`; `tests/integration/test_slice_privileges.py::test_app_audit_cannot_update_or_delete_change_log` |
| 11.1.3. Повторное нажатие не создаёт дубль outbox | Подтверждено | `tests/integration/test_catalog_create_db.py::test_double_submit_same_form_key_creates_one_cat`, `::test_two_simultaneous_creates_same_form_key_make_one_cat`; `tests/integration/test_mock_outbox_db.py::test_repeat_key_after_sent_returns_existing_without_duplicate`, `::test_late_repeat_of_superseded_key_is_noop`, `::test_concurrent_same_key_returns_existing_without_duplicate`, `tests/integration/test_price_change_db.py::test_double_post_same_price_form_adds_one_price`, `::test_double_edit_form_creates_one_operation` |
| 11.1.4. PUT содержит полный JSON и детерминированный `id`; без группы — черновик | Частично | Детерминированный `id`: `tests/test_mock_outbox.py::test_mock_adapter_external_id_is_deterministic`. Черновик без группы: `tests/test_catalog_create.py::test_create_without_group_is_draft`. Полный PUT в Local не формируется: внешней записи нет, payload и коалесценция — вход Evotor-плана |
| 11.1.5. Цена — PATCH; полный PUT с контрольным чтением `quantity`; изменение `quantity` запрещает запись | Не подтверждено (вне Local) | В Local нет живого PUT и `quantity`: адаптер mock, остатки не ведутся. Остаточный риск внешнего изменения вне lock не считается нулевым и остаётся входом K3a/K3b Evotor-плана |
| 11.1.6. Round-trip полей `barcodes`, `description`, `article_number`, `attributes_choices`, `cost_price`, `quantity`, `code`, `classification_code`, `id`, `price`, `type`, `tax`, `measure_name` | Не подтверждено (вне Local) | Внешнего чтения и записи в Local нет; проверка возможна только в K3b/Evotor-плане |
| 11.1.7. Роли `manager`/`owner`; `user_id` из сессии; `user_id` без роли отклоняется | Подтверждено | `tests/test_catalog_update.py::test_card_role_allowed_accepts_manager_and_owner`, `::test_card_role_allowed_rejects_other_roles`, `::test_update_forbidden_without_manager_role`; `tests/test_catalog_create.py::test_create_post_forbidden_without_manager_role`; `tests/test_price_change.py::test_price_post_forbidden_without_manager_role`; `user_id` из сессии: `tests/test_catalog_create.py::test_create_redirects_to_edit`, `tests/test_catalog_update.py::test_update_redirects_after_success`, `tests/test_price_change.py::test_price_post_success_redirects` |
| 11.1.8. Секретов нет в Git, архиве, логах и отчётах | Подтверждено | `tests/test_logging_redaction.py::test_secret_absent_from_plain_log`, `::test_secret_absent_from_http_error`, `::test_production_app_has_no_fault_route`; `tests/test_slice_acceptance.py::test_protocol_has_no_secrets`, `::test_repository_has_no_high_signal_secrets`, `::test_repository_has_no_secret_files`. Repo-wide скан по `git ls-files`: 0 находок по токенам и приватным ключам. `gitleaks` локально не запускался — только CI: `.github/workflows/ci.yml`, gitleaks 8.21.2, `gitleaks detect --source . --redact --verbose` |
| 11.1.9. `legacy_imported` отклоняет изменение любого поля, включая `allow_to_sell`, `type`, `tax`, `measure_name` | Частично | `tests/integration/test_catalog_update_db.py::test_legacy_item_update_is_rejected`, `tests/integration/test_price_change_db.py::test_legacy_price_change_rejected`, `tests/integration/test_slice_functions.py::test_legacy_item_update_rejected`; отказ идёт по статусу в `core.save_catalog_item`, поэтому не зависит от поля. Отдельного перебора `allow_to_sell`/`type`/`tax`/`measure_name` для legacy нет — тест меняет имя |
| 11.1.10. Локальная копия и восстановление: `RESTORE_OK` и сверка числа строк и хеша | Подтверждено | `ops/scripts/backup_check.sh` → `RESTORE_OK`; `tests/integration/test_backup_restore.py::test_restore_round_trip`, `::test_restore_detects_changed_content_with_same_row_count`. `verify_restore` сравнивает схемы, таблицы, число строк, контрольную запись и хеш канонического содержимого каждой таблицы; изменение значения при том же числе строк даёт отказ |

## Известные ограничения

- Хостовые тесты требуют `PYTHONPATH=src`; без него падает
  `tests/test_entrypoint.py::test_import_does_not_start_server`. Команда в
  протоколе включает переменную.
- На хосте тесты приложения требуют несекретных dummy-значений
  `DATABASE_URL_APP_ACCESS`, `DATABASE_URL_APP_AUDIT` и `SESSION_SECRET`
  достаточной длины; без них 6 тестов дают ошибки, а не пропуски.
- `gitleaks` локально недоступен (нет ни на хосте, ни в контейнере); repo-wide
  скан по шаблонам выполнен тестом, gitleaks запускается только в CI.
- Одиночный `enqueue` под ролью `app_api` запрещён моделью прав; очередь
  создаётся только оркестратором `core.save_catalog_change`. Для одиночной
  операции нужна отдельная `SECURITY DEFINER`-команда — вход Evotor-плана.
- Журнал ключей действий растёт по строке на действие; политики хранения нет.
  Для Local объём мал, для R1 нужна отдельная задача.
- Worker в Local отсутствует. При будущем retry переход `sending → error` при
  наличии `queued` по тому же CAT упрётся в частичный индекс: сначала нужно
  слить или закрыть пару. Это вход Evotor-плана.
- Внешние копии отложены решениями D-51 и D-52; проверено только локальное
  восстановление.
- Для боевого контура `migrate.sh` должен поднимать и возвращать членство
  мигратора вокруг `alembic upgrade head`, иначе миграции `0010`, `0011` и
  `0015` завершатся отказом. Это вход планов Deploy и Evotor, в Local не
  исправлялось.
- HTTP-замер идёт через `TestClient` в процессе: измерен путь приложения, но не
  браузерный рендеринг и не сетевая задержка.
- `verify_restore` сверяет содержимое таблиц, но не полную DDL-структуру:
  изменение типа колонки, ограничения или индекса при тех же таблицах и строках
  хешем не ловится. Схемы и набор таблиц проверяются отдельно.

## Исправления по замечаниям владельца

| Замечание | Что сделано | Коммиты |
|---|---|---|
| Очередь: возврат к прежней цене и вытеснение создания | Новый ключ на каждое действие и журнал ключей; повтор формы идемпотентен, включая параллельный; `sending` и `sent` не переписываются; создание дополняется ценой до полного снимка; история и аудит не удаляются; форма цены и правки получают nonce | `7af7e87`, `6bc737f`, `14aefe4`, `c369b62` (миграции `0013`, `0014`) |
| Восстановление не сверяло содержимое | Хеш канонического содержимого каждой таблицы; тест меняет значение при том же числе строк и получает отказ | `e8869d1` |
| Полный набор содержал прежний fail | Шаблон certbot вынесен отдельным артефактом, тест проверяет шаблон и заполненный протокол раздельно | `8e5b008` |
| Нулевая цена не доходила до пользователя | `is_unusual` в `pricing.price_current`, предупреждение в форме цены и карточке; правило нулевой цены и `sellable` не менялись | `9d51f49`, `6d926df` (миграция `0015`) |

## Решение владельца

Статус: **принят с замечаниями**, решение владельца 2026-11-25.

- [ ] Локальный срез принят
- [x] Принят с замечаниями (перечень — разделы «Критерии §11.1.1–11.1.10 →
      доказательство» и «Известные ограничения»)
- [ ] Не принят

Замечания владельца: действующий перечень — разделы «Критерии §11.1.1–11.1.10 →
доказательство» (частично подтверждённые и неподтверждённые вне Local пункты) и
«Известные ограничения». Отдельных новых замечаний к дате решения не поступало.

Основание: сообщение владельца 2026-11-25, зафиксировано исполнителем.

Владелец: ______________________  Подпись: ______________________

Дата: 25.11.2026

## Подпись

Протокол подготовлен исполнителем Task 9, 2026-11-25, на ветке
`r0-slice-local`. Автоматические проверки пройдены.

Решение владельца зафиксировано 2026-11-25: принят с замечаниями; перечень —
разделы «Критерии §11.1.1–11.1.10 → доказательство» и «Известные ограничения».
Срез остаётся локальным: новые внешние записи, изменения на VPS, GitHub, merge
и push не разрешены до отдельного решения по плану Evotor или Deploy.
