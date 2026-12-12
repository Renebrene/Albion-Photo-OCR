-- The pipeline supervisor gained OCR and ARBITRATION stages after
-- schema/031 was written, but the stage CHECK constraints were never widened.
-- Without this, creating any new run fails with
-- pipeline_run_stages_stage_check.
--
-- Rollback: restore the five-stage lists from schema/031.

ALTER TABLE public.pipeline_runs
    DROP CONSTRAINT IF EXISTS pipeline_runs_stage_check;

ALTER TABLE public.pipeline_runs
    ADD CONSTRAINT pipeline_runs_stage_check
    CHECK (stage IN (
        'INGEST', 'PREVIEW', 'DINO', 'OCR', 'HYBRID', 'ARBITRATION', 'QWEN'
    ));

ALTER TABLE public.pipeline_run_stages
    DROP CONSTRAINT IF EXISTS pipeline_run_stages_stage_check;

ALTER TABLE public.pipeline_run_stages
    ADD CONSTRAINT pipeline_run_stages_stage_check
    CHECK (stage IN (
        'INGEST', 'PREVIEW', 'DINO', 'OCR', 'HYBRID', 'ARBITRATION', 'QWEN'
    ));
