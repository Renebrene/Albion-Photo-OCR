-- AI_REPORT: dry-run ИИ-фотоотчёт («Собери фотоотчет …»).
--
-- Тип задания уже обрабатывается воркером (app/jobs/worker.py) и ставится
-- из API (POST /v1/jobs/assistant-report и /media), но в CHECK-констрейнт
-- очереди не попал: INSERT падал с CheckViolation. Здесь список только
-- расширяется значением AI_REPORT; существующие строки проверку проходят.
--
-- Откат: удалить задания типа AI_REPORT и вернуть прежний CHECK
-- из schema/069_repoint_job_type.sql.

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
            'AI_REPORT',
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
