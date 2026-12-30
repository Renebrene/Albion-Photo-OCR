-- Реестр канонических названий (клиент/бренд), собранных из эталонных файлов
-- (например D:\MEGA с месячными папками) для ориентира на этапе «Уточнение».
--
-- Источник истины — человек/эталонные файлы. Строки photo_qwen не меняются;
-- реестр используется как словарь предпочтительных написаний.
--
-- Идемпотентно: безопасно применять повторно.

CREATE TABLE IF NOT EXISTS name_registry (
    id          BIGSERIAL PRIMARY KEY,
    kind        TEXT NOT NULL CHECK (kind IN ('client', 'brand', 'unknown')),
    name        TEXT NOT NULL,
    name_norm   TEXT NOT NULL,
    source      TEXT NOT NULL DEFAULT 'mega_ocr',
    source_path TEXT,
    ocr_model   TEXT,
    ocr_raw     TEXT,
    confidence  REAL,
    created_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT name_registry_kind_norm_uniq UNIQUE (kind, name_norm)
);

CREATE INDEX IF NOT EXISTS idx_name_registry_norm
    ON name_registry (name_norm);

CREATE INDEX IF NOT EXISTS idx_name_registry_kind
    ON name_registry (kind);
