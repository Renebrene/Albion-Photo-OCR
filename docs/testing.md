# Тестирование

## Unit/backend и frontend

```bash
.venv/bin/python -m pytest -q
cd frontend && bun x vitest run tests
```

Backend-тесты по умолчанию не получают `INGEST_DB_PASSWORD`; DB-backed tests
пропускаются. Это сделано потому, что база `photobase_ingest_test` в локальном
развёртывании является рабочими данными, несмотря на суффикс `_test`.

## DB integration tests

Интеграционные тесты выполняют INSERT/UPDATE/DELETE и запускаются только на
отдельной disposable базе, заранее созданной и мигрированной под тесты. Имя
задаётся явно, пароль передаётся обычным `INGEST_DB_PASSWORD` из защищённого
окружения:

```bash
SCENE_TEST_DB=1 \
SCENE_TEST_DB_NAME=scene_fingerprint_ci \
INGEST_DB_PASSWORD='...' \
.venv/bin/python -m pytest tests/test_dino_batch_integration.py -q
```

`tests/conftest.py` откажется выполнять DB integration tests с базой
`photobase_ingest_test`. Не запускайте тесты с `SCENE_TEST_DB=1` против рабочей
БД. Тесты обязаны удалять созданные ими строки в `finally`/fixture teardown;
когда тест обращается к воркерам, он должен использовать отдельную очередь и
не допускать, чтобы сервисные воркеры забрали тестовые задания.

`test_api.py`, `test_api_clients.py` и `test_api_collections.py` приведены к
текущим контрактам (справочник адресов, `period_count`, `recognized_only`).
Для временных фото без HYBRID они вызывают `repository.list_photos/
list_clients(recognized_only=False)`, а не HTTP-маршрут грида.

## Read-only диагностика orphan HYBRID

Чтобы пересчитать связи без изменения строк, запустите отчёт:

```bash
set -a && . ~/.config/scene-fingerprint.env && set +a
.venv/bin/python scripts/audit_orphan_hybrid.py --format csv
```

Скрипт делает только SELECT и показывает HYBRID ID, DINO batch, фактическое
число DINO runs/candidates, queue jobs и run-history links. Не используйте
ручные DELETE/UPDATE для operational rows без отдельного решения владельца.

## UI smoke tests

Vitest монтирует Vue/Quasar в `happy-dom` и подменяет `fetch`; это не проверяет
реальные браузерные загрузки, cookie/session профили и layout на физическом
viewport. Для ручного smoke-test нужны авторизованные сессии каждой роли:
Администратор, Менеджер, Гость.

## БД-тесты в CI (2026-10-23)

`tests/conftest.py` намеренно убирает `INGEST_DB_PASSWORD`, если не задан
`SCENE_TEST_DB=1`, чтобы интеграционные тесты никогда не попали в рабочую базу.
Из-за этого шаг CI «Run the DB-backed test suite against the migrated schema»
долго ничего не проверял: переменные не были заданы, и все БД-тесты молча
пропускались (локально это выглядит как «119 skipped»).

Теперь в job'е `migrations` заданы `SCENE_TEST_DB=1` и
`SCENE_TEST_DB_NAME=photobase_ci`, а база сервис-контейнера называется
`photobase_ci` — не так, как рабочая (`photobase_ingest_test`), иначе conftest
её отвергает и весь прогон падает.

Внимание: база из сервис-контейнера одноразовая, поэтому такое разрешение
допустимо только в CI. Локально для запуска БД-тестов нужна своя одноразовая
база и те же две переменные.

## Дополнение 2026-12-12

- Полные сьюты: бэкенд `pytest` — 1512 passed / 153 skipped; фронтенд
  `vitest` — 489 passed (61 файл). БД-тесты по-прежнему только с явным
  `SCENE_TEST_DB=1` + одноразовой базой (conftest снимает пароль рабочей БД).
- Результаты экспериментов (number-first, сравнение режимов A/B/C, dry-run
  арбитража) сохраняются в БД: `experiment_results` (отчёт jsonb + параметры +
  git-коммит) и `experiment_photo_rows` (строки по фото) — миграции 067/068,
  импорт существующих файлов: `scripts/import_experiment_results.py`.
  Скрипты экспериментов пишут туда автоматически (ошибка БД не валит прогон).
- Живые пилоты режимов на сэмплах (`sample_photo_ids`) — часть регрессии:
  режим C проверен сквозным прогоном run 48 (DINO → HYBRID → OCR спорных →
  арбитраж). Сэмпл без `full_recheck` может молча скипнуть стадии из-за окна
  `photo_since` — для пилотов на уже обработанных фото нужен `full_recheck`.

## См. также

- Мобильное PWA-приложение: `mobile/README.md`, `docs/mobile_pwa_complete_report.md`

## Дополнение 2026-12-25

- `_get_pool()` без `INGEST_DB_PASSWORD` больше не ждёт 60 с в
  `_wait_for_db` — импорт API в тестах ~2 с вместо ~122 с.
- Полные сьюты локально: бэкенд `pytest` — 1657 passed / 153 skipped
  (~62 с), фронтенд `vitest` — 508 passed (64 файла).
