-- «Сырой» вердикт HYBRID отдельно от финала арбитража.
--
-- Раньше `arbitrate_run` перезаписывал `hybrid_final_id` (окончательный выбор
-- после номера/серии/overload-правил), а `get_run_items` и арбитраж читали
-- тот же `hybrid_final_id` как прошлый вердикт HYBRID. Из-за этого ошибочный
-- финал прошлого арбитража сам себя подтверждал: anchor серии/кластера брался
-- из уже «вылеченного» адреса, и повторный `arbitrate_run` закреплял ошибку.
-- `hybrid_verdict_id` хранит неизменный вердикт HYBRID (`hybrid_one`), а
-- `hybrid_final_id` остаётся финальным адресом после арбитража.
--
-- Additive and idempotent. Rollback:
--   ALTER TABLE public.hybrid_results DROP COLUMN IF EXISTS hybrid_verdict_id;

ALTER TABLE public.hybrid_results
    ADD COLUMN IF NOT EXISTS hybrid_verdict_id TEXT;

COMMENT ON COLUMN public.hybrid_results.hybrid_verdict_id IS
    'Чистый вердикт HYBRID (hybrid_one) до арбитража; источники серии/оверлоада, а не прошлый финал арбитража.';

-- Для уже существующих строк арбитражный финал неизвестен исторически:
-- оставляем NULL (читатели подставляют COALESCE(hybrid_verdict_id,
-- hybrid_final_id), т.е. старое поведение до пересчёта/нового прогона).
