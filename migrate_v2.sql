-- v2: descriptive question type + sub-parts, admin audit trail,
-- versatile flag/correction/comment support.
-- Applied 2026-08-03 against the mpsc_study Postgres DB on shiksha-dev.

BEGIN;

-- questions: MCQ-only today. Add a type discriminator + optional
-- lettered sub-parts (a..z) for descriptive/case-study questions.
ALTER TABLE questions
  ADD COLUMN IF NOT EXISTS type text NOT NULL DEFAULT 'mcq',
  ADD COLUMN IF NOT EXISTS subparts jsonb;

ALTER TABLE questions
  DROP CONSTRAINT IF EXISTS questions_type_check;
ALTER TABLE questions
  ADD CONSTRAINT questions_type_check CHECK (type = ANY (ARRAY['mcq'::text, 'descriptive'::text]));

-- question_reports: let a flag target one lettered sub-part, and let a
-- descriptive flag suggest free-text corrected content instead of an
-- MCQ answer index.
ALTER TABLE question_reports
  ADD COLUMN IF NOT EXISTS subpart_label text,
  ADD COLUMN IF NOT EXISTS suggested_text text;

-- question_corrections: per-subpart overrides alongside the existing
-- whole-question fields.
ALTER TABLE question_corrections
  ADD COLUMN IF NOT EXISTS corrected_subparts jsonb;

-- question_comments: one level of reply, edit/soft-delete, admin pin.
ALTER TABLE question_comments
  ADD COLUMN IF NOT EXISTS parent_id integer REFERENCES question_comments(id) ON DELETE SET NULL,
  ADD COLUMN IF NOT EXISTS deleted_at timestamptz,
  ADD COLUMN IF NOT EXISTS updated_at timestamptz,
  ADD COLUMN IF NOT EXISTS is_pinned boolean NOT NULL DEFAULT false;

-- Single append-only audit log for "who changed what, when" across
-- corrections, report-status changes, and comment moderation.
CREATE TABLE IF NOT EXISTS question_audit_log (
  id serial PRIMARY KEY,
  bank_id text NOT NULL,
  question_id text NOT NULL,
  subpart_label text,
  action text NOT NULL CHECK (action = ANY (ARRAY['correction'::text, 'report_status'::text, 'comment_pinned'::text, 'comment_deleted'::text])),
  actor_id integer NOT NULL REFERENCES users(id),
  before jsonb,
  after jsonb,
  note text,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_audit_bank_q ON question_audit_log (bank_id, question_id);
CREATE INDEX IF NOT EXISTS idx_audit_actor ON question_audit_log (actor_id);
CREATE INDEX IF NOT EXISTS idx_audit_created ON question_audit_log (created_at);

COMMIT;
