-- OCR_NUMBER: распознавание номера таблички «Разр. № …» под рекламным щитом.
--
-- Stage идёт после Дино и перед Гибридой (в порядок прогона добавлена стадия
-- OCR между DINO и HYBRID). Флаг отключаемости — settings (`ocr_number_enabled`);
-- при выключенном stage ничего не читается и Гибрид не знает номера.
--
-- Платная информация живёт в производном рядке региона: фото без таблички
-- (нет чтения) — нормальное состояние, а не ошибка. Номер нужен Гибрид для
-- серийной консенсус-вёрдиктов (серия = табличка + кадры) и для стадии
-- «спорные случаи».
--
-- Rollback:
--   ALTER TABLE public.photo_regions DROP COLUMN IF EXISTS plate_status;
--   ... (остальные столбцы) ...
--   ALTER TABLE public.job_queue DROP CONSTRAINT IF EXISTS job_queue_job_type_check;

ALTER TABLE public.job_queue
    DROP CONSTRAINT IF EXISTS job_queue_job_type_check;

ALTER TABLE public.job_queue
    ADD CONSTRAINT job_queue_job_type_check
    CHECK (
        job_type IN (
            'DINO_BATCH',
            'HYBRID_RUN',
            'QWEN_PHOTO',
            'NL_SEARCH',
            'INGEST_DIR',
            'MEDIA_SEARCH',
            'FINGERPRINT_BUILD',
            'VIDEO_TRANSCODE',
            'VIDEO_TRIM',
            'VIDEO_STORYBOARD',
            'PHOTO_PREVIEW',
            'MEDIA_EXPORT',
            'BILLBOARD_DETECT',
            'QWEN_CROP',
            'REFINE',
            'BACKUP',
            'RESTORE',
            'ORIGINALS_CHECK',
            'OCR_NUMBER'
        )
    );

ALTER TABLE public.photo_regions ADD COLUMN IF NOT EXISTS plate_status TEXT
    CHECK (
        plate_status IS NULL
        OR plate_status IN ('PENDING', 'RUNNING', 'DONE', 'FAILED', 'SKIPPED')
    );

ALTER TABLE public.photo_regions ADD COLUMN IF NOT EXISTS plate_number TEXT;

ALTER TABLE public.photo_regions ADD COLUMN IF NOT EXISTS plate_suffix TEXT;

ALTER TABLE public.photo_regions ADD COLUMN IF NOT EXISTS plate_text TEXT;

ALTER TABLE public.photo_regions ADD COLUMN IF NOT EXISTS plate_confidence REAL;

ALTER TABLE public.photo_regions ADD COLUMN IF NOT EXISTS plate_variants JSONB;

ALTER TABLE public.photo_regions ADD COLUMN IF NOT EXISTS plate_crop_path TEXT;

ALTER TABLE public.photo_regions ADD COLUMN IF NOT EXISTS plate_model TEXT;

ALTER TABLE public.photo_regions ADD COLUMN IF NOT EXISTS plate_time_sec REAL;

ALTER TABLE public.photo_regions ADD COLUMN IF NOT EXISTS plate_error TEXT;

ALTER TABLE public.photo_regions ADD COLUMN IF NOT EXISTS plate_finished_at TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS ix_photo_regions_plate_status
    ON public.photo_regions (plate_status);

CREATE INDEX IF NOT EXISTS ix_photo_regions_plate_number
    ON public.photo_regions (plate_number)
    WHERE kind = 'billboard';
