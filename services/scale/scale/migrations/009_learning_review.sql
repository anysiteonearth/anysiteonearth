ALTER TABLE scale.feedback
  ADD COLUMN IF NOT EXISTS review_state text NOT NULL DEFAULT 'not_eligible'
  CHECK (review_state IN ('not_eligible', 'pending', 'approved', 'rejected'));

ALTER TABLE scale.feedback ADD COLUMN IF NOT EXISTS reviewed_by text;
ALTER TABLE scale.feedback ADD COLUMN IF NOT EXISTS review_note text;
ALTER TABLE scale.feedback ADD COLUMN IF NOT EXISTS reviewed_at timestamptz;

UPDATE scale.feedback
SET review_state = 'pending'
WHERE payload->'learning_sample' IS NOT NULL
  AND review_state = 'not_eligible';

CREATE INDEX IF NOT EXISTS feedback_learning_review_idx
  ON scale.feedback(review_state, created_at);
