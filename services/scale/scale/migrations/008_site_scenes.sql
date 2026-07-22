CREATE TABLE IF NOT EXISTS scale.site_scenes (
  id uuid PRIMARY KEY,
  request jsonb NOT NULL,
  status text NOT NULL CHECK (status IN (
    'queued', 'acquiring', 'processing', 'inferencing', 'completed', 'failed'
  )),
  stage text NOT NULL,
  progress integer NOT NULL CHECK (progress BETWEEN 0 AND 100),
  current_revision integer NOT NULL DEFAULT 0 CHECK (current_revision >= 0),
  view_token_hash text NOT NULL,
  edit_token_hash text NOT NULL,
  error jsonb,
  result jsonb,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS scale.scene_revisions (
  scene_id uuid NOT NULL REFERENCES scale.site_scenes(id) ON DELETE CASCADE,
  revision integer NOT NULL CHECK (revision > 0),
  operations jsonb NOT NULL,
  manifest jsonb NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY(scene_id, revision)
);

CREATE TABLE IF NOT EXISTS scale.scene_jobs (
  id uuid PRIMARY KEY,
  scene_id uuid NOT NULL REFERENCES scale.site_scenes(id) ON DELETE CASCADE,
  kind text NOT NULL CHECK (kind IN ('gaussian_ai_edit', 'capture_reconstruct', 'scene_render')),
  request jsonb NOT NULL,
  status text NOT NULL DEFAULT 'queued',
  stage text NOT NULL DEFAULT 'waiting_for_gpu',
  progress integer NOT NULL DEFAULT 0 CHECK (progress BETWEEN 0 AND 100),
  error jsonb,
  result jsonb,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS site_scenes_status_created_idx ON scale.site_scenes(status, created_at);
CREATE INDEX IF NOT EXISTS scene_jobs_status_created_idx ON scale.scene_jobs(status, created_at);

CREATE OR REPLACE FUNCTION scale.claim_site_scene()
RETURNS SETOF scale.site_scenes
LANGUAGE sql SECURITY DEFINER SET search_path = scale, public AS $$
  WITH candidate AS (
    SELECT id FROM scale.site_scenes WHERE status='queued' ORDER BY created_at
    FOR UPDATE SKIP LOCKED LIMIT 1
  )
  UPDATE scale.site_scenes s SET status='acquiring',stage='sampling_observed_dem',
    progress=5,updated_at=now() FROM candidate WHERE s.id=candidate.id RETURNING s.*;
$$;

CREATE OR REPLACE FUNCTION scale.apply_scene_revision(
  p_scene_id uuid, p_base_revision integer, p_operations jsonb, p_manifest jsonb
)
RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = scale, public AS $$
DECLARE next_revision integer;
BEGIN
  UPDATE scale.site_scenes
  SET current_revision=current_revision+1,
      result=jsonb_set(COALESCE(result,'{}'::jsonb),'{manifest}',p_manifest),
      updated_at=now()
  WHERE id=p_scene_id AND current_revision=p_base_revision
  RETURNING current_revision INTO next_revision;
  IF next_revision IS NULL THEN
    RAISE EXCEPTION 'scene revision conflict' USING ERRCODE='40001';
  END IF;
  INSERT INTO scale.scene_revisions(scene_id,revision,operations,manifest)
  VALUES (p_scene_id,next_revision,p_operations,p_manifest);
  RETURN next_revision;
END;
$$;

GRANT SELECT, INSERT, UPDATE ON scale.site_scenes, scale.scene_revisions, scale.scene_jobs
  TO anysite_app_rw;
GRANT EXECUTE ON FUNCTION scale.claim_site_scene() TO anysite_app_rw;
GRANT EXECUTE ON FUNCTION scale.apply_scene_revision(uuid,integer,jsonb,jsonb) TO anysite_app_rw;
