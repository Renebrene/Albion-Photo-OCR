-- OCR_NUMBER: last successful plate result vs. last attempt; best plate per photo.
--
-- Раньше `plate_status`/`plate_number` одновременно означали «результат» и
-- «попытку». Падение процесса оставляло RUNNING со старым номером, а неудачный
-- повтор записывал NULL и стирал ранее прочитанный хороший номер.
--
-- Теперь:
--   * `plate_status`/`plate_number` — только последний успешный результат
--     (DONE или REVIEW); FAILED/SKIPPED/RUNNING их не меняют;
--   * `plate_attempt_*` — состояние последней попытки, включая ошибку;
--   * Hybrid читает только `plate_status = 'DONE'`.
--
-- `photo_plate` — одна строка на фото: лучший DONE-номер. При нескольких
-- разных номерах на фото (две таблички/два кропа) приоритет у правого кропа
-- (right_edge), затем по уверенности, по частоте, right_edge и region_id.
-- Все читатели (Hybrid, грид, качество, «Нераспознанные») должны
-- использовать её, а не первый/min регион.
--
-- Additive and idempotent. Rollback:
--   DROP VIEW IF EXISTS public.photo_plate;
--   DROP INDEX IF EXISTS public.ix_photo_regions_plate_done;
--   ALTER TABLE public.photo_regions
--       DROP COLUMN IF EXISTS plate_attempt_status,
--       DROP COLUMN IF EXISTS plate_attempt_error,
--       DROP COLUMN IF EXISTS plate_attempt_at;

ALTER TABLE public.photo_regions
    ADD COLUMN IF NOT EXISTS plate_attempt_status TEXT;

ALTER TABLE public.photo_regions
    ADD COLUMN IF NOT EXISTS plate_attempt_error TEXT;

ALTER TABLE public.photo_regions
    ADD COLUMN IF NOT EXISTS plate_attempt_at TIMESTAMPTZ;

ALTER TABLE public.photo_regions
    DROP CONSTRAINT IF EXISTS photo_regions_plate_attempt_status_check;

ALTER TABLE public.photo_regions
    ADD CONSTRAINT photo_regions_plate_attempt_status_check
    CHECK (
        plate_attempt_status IS NULL
        OR plate_attempt_status IN ('RUNNING', 'DONE', 'FAILED', 'SKIPPED', 'REVIEW')
    );

CREATE INDEX IF NOT EXISTS ix_photo_regions_plate_done
    ON public.photo_regions (photo_id, plate_number)
    WHERE kind = 'billboard'
      AND plate_status = 'DONE'
      AND plate_number IS NOT NULL;

CREATE OR REPLACE VIEW public.photo_plate AS
WITH aggregated AS (
    SELECT pr.photo_id,
           pr.plate_number,
           max(COALESCE(pr.plate_confidence, 0.0)) AS plate_confidence,
           count(*) AS region_count,
           max(pr.bbox_x + COALESCE(pr.bbox_w, 0)) AS right_edge,
           min(pr.region_id) AS first_region_id
    FROM public.photo_regions AS pr
    WHERE pr.kind = 'billboard'
      AND pr.plate_status = 'DONE'
      AND pr.plate_number IS NOT NULL
    GROUP BY pr.photo_id, pr.plate_number
),
counts AS (
    SELECT photo_id, count(DISTINCT plate_number) AS plate_options
    FROM aggregated
    GROUP BY photo_id
),
ranked AS (
    SELECT a.photo_id,
           a.plate_number,
           a.plate_confidence,
           a.region_count,
           row_number() OVER (
               PARTITION BY a.photo_id
               ORDER BY
                   -- Если на фото несколько разных номеров (два кропа/две таблички),
                   -- берём номер с правого кропа (спорный случай, напр. 3659/3623).
                   CASE WHEN c.plate_options > 1 THEN a.right_edge END DESC NULLS LAST,
                   a.plate_confidence DESC,
                   a.region_count DESC,
                   a.right_edge DESC NULLS LAST,
                   a.first_region_id ASC
           ) AS rank
    FROM aggregated AS a
    JOIN counts AS c USING (photo_id)
)
SELECT photo_id, plate_number, plate_confidence, region_count
FROM ranked
WHERE rank = 1;

-- Происхождение ручного/автоматического override. Автоматику из режима
-- «только нумерация» нельзя больше путать с правкой человека.
ALTER TABLE public.photo_address_overrides
    ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT 'manual';

ALTER TABLE public.photo_address_overrides
    ADD COLUMN IF NOT EXISTS plate_number TEXT;

ALTER TABLE public.photo_address_overrides
    DROP CONSTRAINT IF EXISTS photo_address_overrides_source_check;

ALTER TABLE public.photo_address_overrides
    ADD CONSTRAINT photo_address_overrides_source_check
    CHECK (source IN ('manual', 'numbering', 'legacy'));

COMMENT ON COLUMN public.photo_address_overrides.source IS
    'manual — правка человека, numbering — автоматика OCR, legacy — до schema/065';
