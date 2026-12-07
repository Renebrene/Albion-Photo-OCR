-- Нумерация и маппинг «номер конструкции ↔ юридический адрес».
--
-- 1. У адреса появляется номер конструкции (табличка «Разр. № …» под щитом).
--    Пока маппинг не используется для автоприсвоения, но колонка нужна уже
--    сейчас: XLS-каталог приносит номер вместе с юридическим адресом, а
--    Гибрид/OCR смогут сопоставить прочитанный номер с адресом.
-- 2. `plate_status` получает REVIEW: варианты OCR могут разойтись, и такой
--    регион нельзя сохранить, пока CHECK знает только PENDING..SKIPPED.
--
-- Additive and idempotent. Rollback:
--   ALTER TABLE public.address_directory DROP COLUMN IF EXISTS number;
--   DROP INDEX IF EXISTS public.ix_address_directory_number;
--   ALTER TABLE public.photo_regions DROP CONSTRAINT IF EXISTS photo_regions_plate_status_check;
--   ALTER TABLE public.photo_regions ADD CONSTRAINT photo_regions_plate_status_check
--       CHECK (plate_status IS NULL OR plate_status IN
--              ('PENDING','RUNNING','DONE','FAILED','SKIPPED'));

ALTER TABLE public.address_directory
    ADD COLUMN IF NOT EXISTS number TEXT;

-- Номер ищется при импорте XLS и при сопоставлении OCR-результата с адресом.
CREATE INDEX IF NOT EXISTS ix_address_directory_number
    ON public.address_directory (number)
    WHERE number IS NOT NULL AND btrim(number) <> '';

-- REVIEW — «варианты OCR расходятся, нужна ручная проверка». Статус
-- сохраняется как есть, чтобы такие кадры можно было отфильтровать.
ALTER TABLE public.photo_regions
    DROP CONSTRAINT IF EXISTS photo_regions_plate_status_check;

ALTER TABLE public.photo_regions
    ADD CONSTRAINT photo_regions_plate_status_check
    CHECK (
        plate_status IS NULL
        OR plate_status IN ('PENDING', 'RUNNING', 'DONE', 'FAILED', 'SKIPPED', 'REVIEW')
    );
