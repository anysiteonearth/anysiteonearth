-- Every human map edit is evidence that needs independent review, even when it
-- does not contain a machine-learning label.
UPDATE scale.feedback
SET review_state = 'pending'
WHERE review_state = 'not_eligible';

COMMENT ON COLUMN scale.feedback.review_state IS
  'Independent evidence review state; approved learning samples are separately filtered for export.';
