-- v4: indexes for server-side filtering/pagination on the Question Bank
-- (Phase 4, MPSC Old Questions only). year/difficulty had no index before
-- this; subject/topic and full-text search already did.
--
-- No index on `type` here — verified live, 100% of questions.type is
-- currently 'mcq' (0 descriptive), so it has zero selectivity today.
-- Revisit once the pending Direct/LDE/Descriptive extraction batches
-- (see WIP.md "Future plan") land real descriptive rows.
BEGIN;

CREATE INDEX IF NOT EXISTS idx_questions_year ON questions (year);
CREATE INDEX IF NOT EXISTS idx_questions_difficulty ON questions (difficulty);

COMMIT;
