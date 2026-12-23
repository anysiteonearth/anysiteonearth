ALTER TABLE scale.feedback ADD COLUMN IF NOT EXISTS client_event_id uuid;
ALTER TABLE scale.feedback ADD COLUMN IF NOT EXISTS mission_id uuid;
ALTER TABLE scale.feedback ADD COLUMN IF NOT EXISTS observer_id text;

CREATE UNIQUE INDEX IF NOT EXISTS feedback_client_event_unique
  ON scale.feedback(client_event_id) WHERE client_event_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS feedback_mission_idx
  ON scale.feedback(mission_id, created_at) WHERE mission_id IS NOT NULL;

COMMENT ON COLUMN scale.feedback.client_event_id IS
  'Client-generated idempotency key for delayed or repeated offline field synchronization.';
COMMENT ON COLUMN scale.feedback.mission_id IS
  'Portable GeoJSON field mission that produced this observation.';
