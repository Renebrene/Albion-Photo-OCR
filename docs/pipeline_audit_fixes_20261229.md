# Аудит пайплайна нумерации и исправления (29.12.2026)

Проведён полный разбор кода пайплайна `INGEST → PREVIEW → OCR → DINO → HYBRID → ARBITRATION → QWEN`
(режимы `legacy` / `number_first` / `dino_first_disputed`) и исправления по нему. Ветка `refactor-main-task`,
база — `a0f2de6`. Всё сделанное — в одном коммите поверх этой базы.

## A. Карта и инварианты (кратко)

- **OCR**: `process_photo` → `read_plate` (варианты) → `read_region_result`:
  согласие → `DONE`; конфликт с одним зарегистрированным номером → `DONE` с ним; иначе `REVIEW`
  (`number=None`). Дальше правая плашка (`_read_right_plaque`, при не-`DONE` или незарегистрированном
  номере) и `save_plate_result`. Промежуточный `photo_plate` VIEW: только `DONE` + `plate_number IS NOT NULL`,
  при нескольких номерах — правый кроп (`right_edge`) → confidence → частота → region_id.
- **Deep-scan**: `deep_scan_plate` (полосы + центральный тайбрейкер как дополнительный голос) →
  `process_photo_deep`: пишет в существующий billboard-регион, при его отсутствии создаёт
  synthetic `deep_scan_fullframe`.
- **Number-first (до DINO)**: `build_plan` (владелец по номеру: 1 → skip, 2 → filtered, 3+ → filtered;
  `zero_fp`; экранный guard; серия через `plate_series_corrections` при `full_recheck`) →
  `photo_address_overrides(source='numbering')`.
- **HYBRID** (`runner.hybrid_one`): owner-backed plate (один/два владельца), спец-правило `07_*`→`06_*`,
  серия по табличке, малый отрыв DINO `< 0.01` без номера (до 3 соседей с каждой стороны в burst,
  поддержка любой стороны), `old is None`/`margin < 0.005`, соседи и голоса только в `same_burst`.
- **Арбитраж** (`arbitration.arbitrate_run`): owner-backed plate → series consensus (только без
  номерных слепков) → вердикт HYBRID; затем `_series_plate_decision` / `_series_dino_decision`
  (не перетирают owner-backed); numbering-only ветка вставляет `numbering`-override
  `ON CONFLICT DO NOTHING`; запись `hybrid_results.hybrid_final_id`, `arbitrated_at`.
- **Чтение**: `photo_address_overrides` приоритетнее слепка HYBRID (`_recognized_sql`,
  `_address_ids_clause`); карточка/трейс (`photo_trace`) читает `photo_regions` напрямую.
- **Старые результаты не переписываются автоматически**: после смены логики нужен новый прогон
  HYBRID/ARBITRATION или `full_recheck` (снимает только `numbering`-override).

## B. Найденные проблемы и что сделано

Обозначения: severity P0–P3 по убыванию. «Не менялось» — сознательное решение владельца.

| ID | Было | Решение |
|---|---|---|
| B-01 | `save_plate_result` при `REVIEW`/`DONE` без номера писал `plate_number = NULL` — терялся ранее прочитанный DONE-номер | **Исправлено.** `plate_number = COALESCE(%s::text, plate_number)`, `suffix/text/confidence` через `CASE WHEN number IS NOT NULL … ELSE старое END`, `plate_crop_path = COALESCE(...)`. Статус попытки (`plate_status`, `plate_attempt_*`) обновляется как прежде |
| B-02 | Правая плашка при DONE-номере, отсутствующем в `known_plates`, и registered tie-break в `read_region_result` | **Оставлено как есть** по решению владельца: правило относится к нескольким адресам; плашка с номером может быть не только справа |
| B-03 | `deep_scan_plate`: тайбрейкер принимался с одного голоса даже без большинства (11/22 → тайбрейкер 33 → DONE 33) | **Исправлено.** Тайбрейкер — только дополнительный голос; без строгого большинства результат `REVIEW` |
| B-04 | `process_photo_deep`: `target` выбирался как «первый регион без номера» (после B-01 REVIEW-регион может хранить номер → создавался лишний synthetic-регион); при отсутствии номера возвращался статус `DONE` | **Исправлено.** `target = regions[0]`; статус без номера прокидывается из `deep_scan_plate` (`NONE`/`REVIEW`) |
| B-05 | `no_crop` считал synthetic-регион `deep_scan_fullframe` кропом; админ-фильтры `no_number`/`no_crop` применялись поверх `recognized_only=True` (нераспознанные фото не видны) | **Исправлено.** `no_crop`: `pr.detector IS DISTINCT FROM 'deep_scan_fullframe'`; при `no_number`/`no_crop` `recognized_only` снимается (фильтр по всей выборке); подсказки UI обновлены |
| B-06 | Карточка/`photo_trace` показывала номер последнего OCR-региона (включая REVIEW), а пайплайн — `photo_plate` (DONE, приоритет правого края) | **Исправлено.** Регион выбирается по `photo_plate` → любой DONE → последний сохранённый (REVIEW-фолбэк); `photo_plate` присоединяется до LATERAL |
| B-07 | `number_first.build_plan`: любой существующий override навсегда исключал фото из DINO; устаревший `numbering`-override на другой адрес не перепривязывался | **Исправлено.** `_existing_overrides` отдаёт `address_id`/`source`; `numbering` на другой адрес перепривязывается к текущему владельцу номера (`assignments[photo_id] = owner_id`), `apply_overrides` делает `ON CONFLICT DO UPDATE … WHERE o.source = 'numbering'`; `manual`/`legacy` не трогаются |
| B-08 | `_stage_ocr`: deep-добор отключался при любом `failed_photos > 0` | **Исправлено.** Условие `failed_photos == 0 or done_photos > 0` — частичный сбой основных job-ов добор не отключает |
| B-09 | Недостижимая ветка `elif` side-A в `arbitrate_run` (подмножество предыдущей ветки) и мёртвые ключи `preferred_side_a*` | **Исправлено.** Ветка и мёртвые ключи удалены; side-A работает через `_number_only_address_id` |
| B-10 | `select_new_photos` (`scan_only_new=true`, дефолт) исключал фото с любым DONE-номером, включая шумовой незарегистрированный | **Исправлено.** Исключаются только фото с DONE-номером, зарегистрированным в `address_directory` (active, `btrim`); подпись в UI уточнена |
| B-11 | `select_photo_ids` требует billboard-регион, поэтому фото без кропа в автоматический deep-добор не попадали (synthetic-регион достижим только вручную) | **Исправлено.** Новая `select_photos_without_region(run)` (фото окна без billboard-региона, без лимита — решение владельца); `_stage_ocr` при `mode="all"` (вкл. `full_recheck`) добавляет их в deep-добор с дедупликацией |
| B-12 | `same_burst` возвращал `True`, если у любого фото нет даты/папки — фото без даты получали голоса соседей из любых папок в `runner.hybrid_one` | **Исправлено.** Известные папки сверяются всегда (разные → `False`); без папки — прежнее позиционное `True`; без даты в той же папке — `True` |
| B-13 | При полном number-first разрешении HYBRID/ARBITRATION пропускались с сообщениями «нет DINO batch» / «нет HYBRID run» | **Исправлено (сообщения).** «номер-first: все фото разрешены номером — HYBRID/арбитраж не нужен»; описание в `docs/sorting_numbering_hybrid.md` §9. Финальный адрес — из `photo_address_overrides(source='numbering')`; старые `hybrid_results` не переписываются |
| B-14 | Расхождения доков/комментариев с кодом: `ocr_config` («off по умолчанию» vs JSON `enabled/mode=all`), шапка `schema/065_plate_attempt.sql` (порядок `photo_plate`), дефолт `QWEN_MODEL` (8b — env-fallback, рабочая модель в настройках) | **Исправлено.** Комментарии/докстринги; дефолты кода не менялись; SQL VIEW не менялся, миграция не перезапускалась |
| B-15 | Мёртвая ветка `device == "both"` / `use_dual` в `ocr.run` | **Исправлено.** Удалена; нормализация `both → gpu` и `chunk_device` оставлены |

## C. Изменённые файлы

- `app/billboard/database.py` — `save_plate_result` (B-01).
- `app/billboard/ocr.py` — `deep_scan_plate` (B-03), `process_photo_deep` (B-04), `select_new_photos` (B-10),
  `select_photos_without_region` (B-11), удаление мёртвой ветки `both` (B-15).
- `app/billboard/ocr_config.py`, `schema/065_plate_attempt.sql`, `app/qwen/config.py` — комментарии (B-14).
- `app/api/repository.py` — `_photo_where` (B-05), `photo_trace` (B-06).
- `app/hybrid/number_first.py` — `_existing_overrides`, `build_plan`, `apply_overrides` (B-07).
- `app/hybrid/arbitration.py` — удалена недостижимая ветка (B-09).
- `app/hybrid/series.py` — `same_burst` (B-12).
- `app/supervisor/runs.py` — `_stage_ocr` deep-добор (B-08, B-11), сообщения HYBRID/ARBITRATION (B-13).
- `frontend/src/pages/PhotosGrid.vue` — подсказки админ-фильтров (B-05);
  `frontend/src/components/OcrNumberStage.vue` — подпись «Только новые фото» (B-10).
- `docs/sorting_numbering_hybrid.md` — пояснение §9 (B-13).
- Тесты: `tests/test_ocr_number_stage.py` (+13), `tests/test_pipeline_runs.py` (+5), `tests/test_number_first.py` (+3),
  `tests/test_photos_filters.py` (+3), `tests/test_api_sort_status.py` (+1), `tests/test_hybrid_series.py` (+1 кейс),
  `tests/test_pipeline_number_first.py` (+3).

## D. Проверки

- `pytest` по затронутым модулям (ocr_number_stage, pipeline_runs, pipeline_number_first, number_first,
  hybrid_series, hybrid_runner, hybrid_arbitration, photos_filters, api_sort_status, api_photo_address,
  full_recheck, billboard_detection): **295 passed, 3 skipped** (DB-зависимые, как и раньше).
- `npm run test` (frontend): 64 files / 509 tests passed; `npm run build`: успешно.
- `git diff --check` — чисто.
- Тесты — юнит-уровня (fake-connection / SQL-проверки): реальный SQL на PostgreSQL не исполнялся
  (нужна disposable test DB через `SCENE_TEST_DB=1`).

## E. Данные рабочей БД на момент аудита (read-only)

Запросы выполнялись в транзакции `SET TRANSACTION READ ONLY`, БД `photobase_ingest_test`.

| Показатель | Фото |
|---|---|
| Всего фото / с превью | 49 939 / 49 907 |
| **Без DONE-номера (`photo_plate`)** | **7 316** (14,6 %), из них с превью 7 287 |
| — `plate_attempt_status='DONE'`, номер не прочитан | 5 622 |
| — OCR никогда не запускался | 1 212 |
| — `REVIEW` | 276 |
| — `RUNNING` (зависло) | 1 |
| — нет billboard-региона | 215 |
| С DONE-номером, не зарегистрированным в `address_directory` | 2 288 (161 созданы за 7 дней) |
| Пул `select_new_photos` после B-10 (нет зарегистрированного DONE-номера) | 9 603 (с превью 9 574; из окна 7 дней — 428) |
| Без billboard-региона, окно 7 дней (кандидаты deep-добора B-11) | 18 |

Топ незарегистрированных «номеров»: `123` (120), `123456` (92), `1234` (83), `1392` (51), `829` (39),
`88555` (34), `77777` (34), `9501` (29), `10` (26), `275714` (25) — явный шум OCR.

## F. Что учесть после выкладки

- **БД автоматически не переписывается**: уже затёртые номера (B-01) не восстановятся; устаревшие
  `numbering`-override перепривяжутся при следующем прогоне number-first (окно `scan_days` или
  `full_recheck`); старые `hybrid_results` обновятся только новым HYBRID/ARBITRATION.
- **Нагрузка**: фото без billboard-региона в `mode="all"` теперь автоматически идут в deep-добор
  без лимита (215 фото всего, 18 за 7 дней); шумовые незарегистрированные DONE-номера (2 288)
  снова попадают в `scan_only_new` и будут перечитываться в пределах окна.
- **Не сделано / осознанно оставлено**: B-02 (правая плашка), смежный B-07 случай (номер перестал
  быть однозначным, а старый `numbering`-override приоритетен до `full_recheck`), ручной `ocr.run`
  из UI без `photo_ids` по-прежнему выбирает фото только с billboard-регионом (B-11 касается стадии
  пайплайна).
- **Миграций нет**; правка `schema/065_plate_attempt.sql` — только комментарий.
