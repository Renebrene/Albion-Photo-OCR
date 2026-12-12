-- Попарные строки экспериментов (actual.jsonl: одно фото = одна строка
-- с режимом number-first, таймингами и кандидатами DINO). Связаны с
-- experiment_results (schema/067): удаление отчёта сносит его строки.
--
-- Rollback: DROP TABLE public.experiment_photo_rows;

CREATE TABLE IF NOT EXISTS public.experiment_photo_rows (
    id BIGSERIAL PRIMARY KEY,
    experiment_id BIGINT NOT NULL
        REFERENCES public.experiment_results(id) ON DELETE CASCADE,
    photo_id TEXT NOT NULL,
    mode TEXT,
    embed_sec DOUBLE PRECISION,
    descriptor_sec DOUBLE PRECISION,
    filtered_rank_sec DOUBLE PRECISION,
    full_rank_sec DOUBLE PRECISION,
    filtered_best TEXT,
    full_best TEXT,
    filtered_score DOUBLE PRECISION,
    full_score DOUBLE PRECISION,
    filtered_margin DOUBLE PRECISION,
    full_margin DOUBLE PRECISION,
    error TEXT,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_experiment_photo_rows_exp_photo
    ON public.experiment_photo_rows (experiment_id, photo_id);

CREATE INDEX IF NOT EXISTS ix_experiment_photo_rows_exp_mode
    ON public.experiment_photo_rows (experiment_id, mode);
