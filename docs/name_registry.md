# Реестр канонических названий (`name_registry`)

Дата: 2026-12-31

## Назначение

`public.name_registry` — справочник канонических имён клиент/бренд. Он используется этапом «Уточнение» как внешний ориентир: написания QWEN приводятся к имени из реестра, если `skeleton()` совпадает. Таблица описана в `schema/075_name_registry.sql`.

Поля: `kind` (`client`/`brand`/`unknown`), `name`, `name_norm`, `source`, `source_path`, `ocr_model`, `ocr_raw`, `confidence`, `updated_at`. Уникальность — `(kind, name_norm)`.

## Источники

- `mega_ocr` — скрипт `scripts/build_name_registry_from_mega.py` читает только папки-месяцы MEGA, получает видимый текст кадров через Ollama vision (`qwen3-vl:2b-instruct`), имя файла как канон не используется. Dry-run пишет в тестовую БД (`--dry-run`, `--test-db`), `--promote`/`--promote-only` — идемпотентный upsert в основную.
- `similar_unify` — жадное объединение одиночных кадров (`app/refine/singleton_unify.py`), см. ниже.
- `variant_fold` — умный поиск вариантов по справочнику (`scripts/fold_name_variants.py`).

## Умный поиск вариантов

`scripts/fold_name_variants.py` сравнивает сырые значения `photo_qwen.client/brand` с реестром по `skeleton()` и edit-distance (`text_similarity`), порог 0.9. Поддерживает режимы:

```bash
.venv/bin/python scripts/fold_name_variants.py            # dry-run
.venv/bin/python scripts/fold_name_variants.py --apply    # записать алиасы
.venv/bin/python scripts/fold_name_variants.py --repair-aliases --apply
```

Найденные варианты уходят в `client_aliases` с `actor='variant_fold'` / `'variant_fold_repair'` / `'variant_fold_manual'`, поэтому правая панель и будущее уточнение видят одно имя вместо «Сбер/Сбербанк» или «щаурма от души/Шаурма от души». Префиксные «дополнения» массово не применяются (риск склеить разные бренды); точечные исправления вносятся вручную.

## Юридические формы

`app/refine/logic.py::strip_legal_form()` убирает ведущие `ООО`, `АО`, `ЗАО`, `ПАО`, `ГМБХ`, `GmbH`, `LLC`, `Inc` и т.п., а также обрамляющие кавычки. Применяется при уточнении, в реестре и при создании алиасов (`actor='legal_form_normalization'`, `'legal_form_facet_merge'`). Частичные кавычки внутри имени (`ЖК «Империя»`) сохраняются.
