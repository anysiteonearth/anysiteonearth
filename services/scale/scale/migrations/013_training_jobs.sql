CREATE TABLE IF NOT EXISTS scale.training_jobs (
  id uuid PRIMARY KEY,
  version text NOT NULL CHECK (version ~ '^[a-zA-Z0-9][a-zA-Z0-9._-]{1,79}$'),
  requested_by text NOT NULL,
  operation text NOT NULL DEFAULT 'train' CHECK (operation IN ('train','activate')),
  reason text,
  CHECK (operation = 'train' OR length(btrim(reason)) >= 3),
  previous_version text,
  status text NOT NULL DEFAULT 'queued'
    CHECK (status IN ('queued','processing','completed','failed')),
  stage text NOT NULL DEFAULT 'waiting_for_worker',
  progress integer NOT NULL DEFAULT 0 CHECK (progress BETWEEN 0 AND 100),
  metrics jsonb,
  error jsonb,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS training_jobs_one_active_idx
  ON scale.training_jobs ((true)) WHERE status IN ('queued','processing');

CREATE UNIQUE INDEX IF NOT EXISTS training_jobs_train_version_idx
  ON scale.training_jobs (version) WHERE operation = 'train';

CREATE OR REPLACE FUNCTION scale.claim_training_job()
RETURNS SETOF scale.training_jobs
LANGUAGE sql
VOLATILE
AS $$
  WITH candidate AS (
    SELECT id FROM scale.training_jobs
    WHERE status = 'queued'
       OR (status = 'processing' AND updated_at < now() - interval '30 minutes')
    ORDER BY created_at
    FOR UPDATE SKIP LOCKED LIMIT 1
  )
  UPDATE scale.training_jobs AS job
  SET status='processing', stage='starting_job', progress=5, updated_at=now()
  FROM candidate WHERE job.id=candidate.id
  RETURNING job.*;
$$;

GRANT SELECT, INSERT, UPDATE ON scale.training_jobs TO anysite_app_rw;
REVOKE ALL ON FUNCTION scale.claim_training_job() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION scale.claim_training_job() TO anysite_app_rw;
