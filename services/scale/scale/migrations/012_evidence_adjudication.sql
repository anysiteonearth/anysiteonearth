ALTER TABLE scale.feedback
  ADD COLUMN IF NOT EXISTS adjudication_history jsonb NOT NULL DEFAULT '[]'::jsonb;

CREATE OR REPLACE FUNCTION scale.resolve_evidence_conflict(
  p_feedback_id uuid,
  p_accept_new boolean,
  p_reviewer_id text,
  p_note text
) RETURNS TABLE(feedback_id uuid, review_state text)
LANGUAGE plpgsql
AS $$
DECLARE
  candidate scale.feedback%ROWTYPE;
  resolution jsonb;
BEGIN
  SELECT * INTO candidate
  FROM scale.feedback
  WHERE id = p_feedback_id AND scale.feedback.review_state = 'pending'
  FOR UPDATE;

  IF NOT FOUND THEN
    RETURN;
  END IF;

  resolution := jsonb_build_object(
    'decision', CASE WHEN p_accept_new THEN 'accepted_new' ELSE 'kept_canonical' END,
    'reviewer_id', p_reviewer_id, 'note', p_note, 'at', now()
  );

  IF p_accept_new THEN
    UPDATE scale.feedback AS prior
    SET review_state = 'rejected',
        payload = CASE WHEN payload ? 'learning_sample'
          THEN jsonb_set(payload, '{learning_sample,review_state}', '"rejected"'::jsonb, true)
          ELSE payload END,
        adjudication_history = adjudication_history || jsonb_build_array(
          jsonb_build_object('decision', 'superseded', 'reviewer_id', p_reviewer_id,
                             'note', p_note, 'at', now()))
    WHERE prior.analysis_id = candidate.analysis_id
      AND prior.target_type = candidate.target_type
      AND prior.target_id = candidate.target_id
      AND prior.review_state = 'approved';
  END IF;

  UPDATE scale.feedback
  SET review_state = CASE WHEN p_accept_new THEN 'approved' ELSE 'rejected' END,
      reviewed_by = p_reviewer_id,
      review_note = p_note,
      reviewed_at = now(),
      payload = CASE WHEN payload ? 'learning_sample'
        THEN jsonb_set(payload, '{learning_sample,review_state}',
          to_jsonb(CASE WHEN p_accept_new THEN 'approved' ELSE 'rejected' END::text), true)
        ELSE payload END,
      adjudication_history = adjudication_history || jsonb_build_array(resolution)
  WHERE id = p_feedback_id;

  RETURN QUERY SELECT p_feedback_id,
    CASE WHEN p_accept_new THEN 'approved'::text ELSE 'rejected'::text END;
END;
$$;

GRANT EXECUTE ON FUNCTION scale.resolve_evidence_conflict(uuid,boolean,text,text)
  TO anysite_app_rw;
