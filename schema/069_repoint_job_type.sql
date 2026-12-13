-- REPOINT_ORIGINALS: перевеска путей/названий оригиналов (Инспектор →
-- «Перевес путей/названий», кнопка «Проверить» у превью «без оригиналов»).
--
-- Тип задания уже обрабатывается воркером (app/jobs/worker.py) и ставится
-- через enqueue_repoint_originals, но в CHECK-констрейнт очереди не попал:
-- INSERT падал с CheckViolation, API отдавал 500 «Не удалось выполнить
-- запрос» на обе кнопки «Проверить» перевеса (13.12.2026, живой журнал
-- scene-api). Здесь список только расширяется значением REPOINT_ORIGINALS;
-- существующие строки проверку проходят без изменений.
--
-- Откат: удалить задания типа REPOINT_ORIGINALS и вернуть прежний CHECK
-- из schema/063_ocr_number.sql.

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
            'OCR_NUMBER',
            'REPOINT_ORIGINALS'
        )
    );
