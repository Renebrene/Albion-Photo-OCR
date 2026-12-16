-- Финальный вердикт арбитража принят без порога уверенности.
--
-- arbitrate_run проставляет arbitrated_at каждому обработанному DONE-вердикту
-- гибрида (и обновляет hybrid_final_id). Чтение принятого адреса
-- (app/api/repository.py) по этому маркеру не применяет порог low_score/
-- min_margin: фото с вердиктом арбитража — в т.ч. по соседям/серии —
-- считается распознанным и выходит из корзины «Требуют проверки».
--
-- Откат: ALTER TABLE public.hybrid_results DROP COLUMN arbitrated_at;

ALTER TABLE public.hybrid_results
    ADD COLUMN IF NOT EXISTS arbitrated_at TIMESTAMPTZ;
