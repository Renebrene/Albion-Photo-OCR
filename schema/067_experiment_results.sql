-- Результаты тестовых/экспериментальных прогонов (number-first эксперименты,
-- dry-run арбитраж и т.п.) раньше жили только в data/experiments/*/report.json
-- -- gitignored папке на одном диске. Таблица хранит полный отчёт как jsonb
-- для будущих сравнений; сам файл на диске остаётся источником для
-- попарных (actual.jsonl) данных.
--
-- Rollback: DROP TABLE public.experiment_results;

CREATE TABLE IF NOT EXISTS public.experiment_results (
    id BIGSERIAL PRIMARY KEY,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    git_commit TEXT,
    params JSONB NOT NULL DEFAULT '{}'::jsonb,
    report JSONB NOT NULL,
    source_path TEXT,
    row_count INTEGER,
    generated_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_experiment_results_kind_name
    ON public.experiment_results (kind, name, created_at DESC);
