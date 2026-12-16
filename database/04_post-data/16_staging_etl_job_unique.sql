-- Enforce one worksheet job per import batch.
--
-- This migration intentionally fails with a diagnostic if duplicate jobs
-- already exist. Resolve those duplicates before applying the unique index.

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM staging.etl_job
        GROUP BY import_batch_id, job_name
        HAVING count(*) > 1
    ) THEN
        RAISE EXCEPTION
            'Cannot add staging.etl_job uniqueness: duplicate (import_batch_id, job_name) rows exist';
    END IF;
END
$$;

CREATE UNIQUE INDEX IF NOT EXISTS etl_job_batch_job_key
    ON staging.etl_job USING btree (import_batch_id, job_name);
