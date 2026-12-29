-- Выбор номера в view `photo_plate`: зарегистрированный в справочнике
-- номер (address_directory.number) важнее случайного OCR-шума с
-- confidence 1.0, который мог перебить полезный номер с confidence 0
-- (например, 8207/123 против 8297/8075). Внутри группы — прежний порядок:
-- правый кроп, уверенность, частота, right_edge, region_id.
-- Additive and idempotent (CREATE OR REPLACE VIEW). Rollback:
--   повторить определение view из schema/065_plate_attempt.sql.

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
known_numbers AS (
    SELECT DISTINCT btrim(number) AS number
    FROM public.address_directory
    WHERE active
      AND number IS NOT NULL
      AND btrim(number) <> ''
),
ranked AS (
    SELECT a.photo_id,
           a.plate_number,
           a.plate_confidence,
           a.region_count,
           row_number() OVER (
               PARTITION BY a.photo_id
               ORDER BY
                   CASE WHEN k.number IS NOT NULL THEN 1 ELSE 0 END DESC,
                   -- Если на фото несколько разных номеров (два кропа/две
                   -- таблички), берём номер с правого кропа (3659/3623).
                   CASE WHEN c.plate_options > 1 THEN a.right_edge END DESC NULLS LAST,
                   a.plate_confidence DESC,
                   a.region_count DESC,
                   a.right_edge DESC NULLS LAST,
                   a.first_region_id ASC
           ) AS rank
    FROM aggregated AS a
    JOIN counts AS c USING (photo_id)
    LEFT JOIN known_numbers AS k
           ON k.number = btrim(a.plate_number)
)
SELECT photo_id, plate_number, plate_confidence, region_count
FROM ranked
WHERE rank = 1;
