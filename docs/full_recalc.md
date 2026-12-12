# Полный пересчёт всей базы

В **Технический раздел → Сортировка** нажмите **«Полный пересчёт всей базы»**.
Это один запуск; отдельно запускать DINO, OCR, HYBRID, Арбитраж, QWEN, CLIP
и чистку не нужно. До нажатия можно сохранить текущие настройки. Ручные правки
адресов и описаний не перезаписываются; автоматические назначения
`photo_address_overrides.source='numbering'` пересоздаются. Уже идущий прогон
нужно дождаться или остановить.

## Когда нажимать

Одна и та же кнопка подходит для любого изменения:

| Изменение | Что делает полный пересчёт |
|---|---|
| Новые оригиналы | Полный обход папки; INGEST не пропускает старый корпус; PREVIEW/DINO/OCR/HYBRID/ARBITRATION/QWEN идут для всех подготовленных фото |
| Удалённые оригиналы | Удаляет записи `photos` только для файлов внутри выбранной папки, которые подтверждённо исчезли; не чистит, если папка/том недоступны; зависимые результаты удаляются каскадно. Оригиналы не удаляет |
| Переименованные оригиналы | Ищет тот же `photo_id` среди файлов папки; при единственном найденном файле обновляет `source_path` и `filename`; не создаёт дубль и не угадывает при неоднозначности. Сначала попытка починки переименования, затем проверка пропавших файлов |
| Изменение слепков | Перечитывает активные слепки и связи; `FORCE_RERUN` пересчитывает всех кандидатов; старые DINO/HYBRID сохраняются как история, но новые результаты становятся последними; удалённые/отключённые слепки не участвуют. После пересоздания `photo_regions` OCR/crop-данные читаются заново |
| Новые номера в Адресах | Заново загружает `address_directory`; `number` заполняется заранее цифрами; `scan_only_new=false` принудительно перечитывает уже прочитанные таблички; пересчитывает номер→адрес, Арбитраж, серии и приоритет номера; прежние автоматические `numbering`-назначения снимаются, чтобы не держать старый адрес |
| Crops / описания | DINO заново создаёт `photo_regions`, кропы и `plate_crop_path`; OCR заполняет `plate_*`; QWEN повторно анализирует crops и, когда нужно, полный кадр; CLIP полностью пересобирается (`clip_rebuild.py --full`); «Уточнение» запускается, если включено |

## API и точные флаги

Кнопка вызывает `POST /v1/pipeline/start`. Есть эквивалентный alias
`POST /v1/recalc/full` (`fullRecalc()` в `frontend/src/api/client.js`); он
ничего не дублирует, а передаёт те же параметры `start_pipeline_run`.

```json
{
  "full_recheck": true,
  "scan_days": null,
  "skip_qwen": false,
  "skip_refine": false
}
```

`POST /v1/recalc/full` сам включает `full_recheck`, обнуляет `scan_days` и
выключает `skip_qwen` / `skip_refine`. `folder`, `mode`, `address_ids`,
`numbering_only_*`, `scan_only_new`, `mode`, `scan_days`, другие разовые
настройки не сбрасываются кнопкой; полный пересчёт не чистит сохранённые
переключатели Технического раздела.

При `full_recheck=true` supervisor принудительно:

- `_stage_ingest`: полный обход, `scan_days=null`; внутренний `scan_from`
  сброшен; `photo_since` не ограничивает старые фото; `resync_originals`;
  удаление **только**
  `photo_address_overrides.source='numbering'`; `manual` и `legacy` остаются;
- `_stage_dino`: `FORCE_RERUN` по всем фото с превью, заново `replace_regions`
  `photo_regions`, crops `crop_path`, `plate_crop_path`, `plate_*`, `qwen_*`
  для перечитывания; не `resetSorting`, не `numbering_only_*`, не `reset_all`;
- `_stage_ocr`: `mode=all`, `scan_only_new=false`, не применяется
  `select_new_photos`, `enabled` / `run_after_sort` не блокируют; `address_ids`
  и `numbering_only_address_ids`, `numbering_only_enabled` не очищаются;
- `_stage_hybrid`, `_stage_arbitration`: заново HYBRID → ARBITRATION; порядок
  OCR → HYBRID → ARBITRATION → QWEN → REFINE → CLIP; early QWEN отключён;
- `_stage_qwen`: все не `manual-edit` фото, `QWEN_PHOTO`, затем «Уточнение»,
  если включено; постоянный `qwen_in_pipeline` не блокирует FULL_RECHECK;
- CLIP: `scripts/clip_rebuild.py --full`, `CUDA_VISIBLE_DEVICES=""`,
  `CUDA` не используется; `clip_embeddings.npy`, `clip_meta.jsonl`,
  `clip_index.faiss` пересоздаются, `region_id`, `crop_path`, `kind='billboard'`
  берутся заново. Не отдельный `scan_bins`, он read-only.

`scan_bins` — **read-only диагностика**, не пересчёт:
`.venv/bin/python scripts/scan_bins.py --json`. Проверять `mismatch`,
`not_in_pool`, `no_number`, `unmapped`, `review`, `failed`, `skipped`,
`running`, `number_in_pool`, `number_matches_bin`, `matching`; `scan_bins`
сам не запускает OCR/DINO/HYBRID/ARBITRATION/QWEN/CLIP. После запуска также
проверить `check_originals.py`, `photo_address_overrides.source='manual'`,
`photo_address_overrides.source='legacy'`, `screens`, `legal_address`,
`simple_address`, `format`, `city`, `scope`, `panel_group`, `sort_order`,
`created_at`, `fingerprints`, `address_directory.number` и отсутствие новых
адресов; `numbers_only` не меняет ничего, кроме `number` + `updated_at`, но
отдельный импорт «Только номера» не заменяет полный пересчёт.

## Особые случаи

### Один номер — две стороны, нет слепков

Если **один и тот же номер** стоит у **двух адресов-сторон одной не-экранной
конструкции**, и для распознавания **нет ни одного слепка**, конфликт
разрешается в пользу **стороны `A`**. Создаётся `photo_address_overrides`
с `source='numbering'`, `address_id` стороны `A`, `plate_number=<номер>`.
Сторона `B`, `A1`, `A2` сами по себе не выбираются, если отдельной стороны
`A` нет. `photo_address_overrides` уже занятое значение, в том числе ручная
правка, не перезаписывается. Экраны исключаются.

Дополнительно, когда есть слепки, обычное правило «номер важнее HYBRID»
ограничивает выбор слепками владельца номера; при общем номере двух сторон
сторону внутри владельца выбирает DINO-score, если `A`/`B` не задана явно
другим правилом.

### Что остаётся ручным

- нечитаемые/повреждённые оригиналы;
- неоднозначные переименования;
- неоднозначные или отсутствующие совпадения адресов/номеров;
- конфликтующие номера, не относящиеся к правилу «сторона A»;
- `photo_address_overrides.source='manual'`;
- QWEN `qwen_model='manual-edit'`;
- конфликты регистрации с тем же `photo_id`, но другими метаданными;
- оригиналы вне выбранной папки;
- новые адреса из XLS: режим «Только номера» не создаёт их.

## Минимальный выбор, если изменился только один фактор

| Что изменилось | Полный пересчёт не нужен; запустите |
|---|---|
| Только `address_directory.number`, таблички уже прочитаны | **Арбитраж** для соответствующих `hybrid_run_id`, затем **Обновить**; `scan_bins` read-only проверяет, не пересчитает. Одна кнопка **«Полный пересчёт»** — проще и надёжнее, но дороже |
| Только новые номера, но таблички не прочитаны | **Нумерация**, `enabled=on`, `mode=all`, `scan_only_new=off`, запуск; затем **Арбитраж**; сохранить `numbering_only_*`, не очищать выбранные списки |
| Только QWEN-описания/crop-поля | **Описание → Запустить описание → Перезапись**; QWEN `full_frame` не равен rebuild `photo_regions` |
| Только CLIP | `CUDA_VISIBLE_DEVICES="" .venv/bin/python scripts/clip_rebuild.py`; `--full`, если crop заменялись/удалялись |

## Проверка после запуска

1. Дождаться очереди: нет `PENDING` / `RUNNING`; отдельно посмотреть `FAILED`.
2. Обновить грид; `scan_bins` можно запускать read-only:
   `.venv/bin/python scripts/scan_bins.py --json`.
3. Смотреть `mismatch`, `not_in_pool`, `no_number`, `unmapped`, `review`, `failed`;
   `mismatch` не обязан обнуляться автоматически без слепок, кандидатов, адресов,
   ручных правок или устранения конфликта номера.
4. В полном прогоне манифест `originals_sync` показывает `checked`, `renamed`,
   `removed`, `root_unavailable`; `renamed_items` хранит примеры.
5. `check_originals.py`, превью/orphan-отчёты и `clip_rebuild --full` можно
   использовать для отдельной уборки, если нужно; полный пересчёт не требует
   отдельных команд.

**Данные:** перед массовыми изменениями сохранить backup; полный пересчёт
сохраняет историю, но не является подменой backup.

## Дополнение 2026-12-12: режимы и остановленный run 13

- Полный пересчёт идёт выбранным режимом (`pipeline_mode` в манифесте):
  A — DINO → OCR, B — OCR → DINO (skip по однозначному номеру), C — DINO →
  HYBRID → OCR спорных → арбитраж. Дефолт — B.
- Run 13 (12.12, `full_recheck`, папка «новаябазафото») остановлен на стадии OCR:
  49 job'ов DONE (4900 фото — номера уже в БД и не пропадут), 413 CANCELLED,
  прогон `STOPPED`. Продолжать полным перечитом всех табличек не стали:
  для сравнения режимов использованы тесты на сохранённых слоях (пул сен–дек
  2026 и весь корпус, `experiment_results` 19–27 в БД).
- Ежедневная работа — не `full_recheck`, а обычный инкрементный прогон
  (+500–1000 фото/день, окно после прошлого DONE, `scan_only_new=true`).
