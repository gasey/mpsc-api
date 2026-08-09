-- v3: rank-additive RBAC (learner < moderator < reviewer < editor < admin < owner),
-- replacing the old binary user/admin role.
-- Applied against the mpsc_study Postgres DB on shiksha-dev.

BEGIN;

-- Drop the old binary constraint before remapping roles, since neither
-- 'learner' nor 'owner' satisfy it.
ALTER TABLE users DROP CONSTRAINT IF EXISTS users_role_check;

-- Old 'user' role -> new bottom tier 'learner' (same capabilities: file
-- reports, comment, note, mock attempts — nothing role-gated above that).
UPDATE users SET role = 'learner' WHERE role = 'user';

-- gasey gains the one new capability (user.role.assign) the other three
-- seeded admins don't get; everyone else keeps their current role name.
UPDATE users SET role = 'owner' WHERE username = 'gasey';

ALTER TABLE users ADD CONSTRAINT users_role_check
  CHECK (role IN ('learner', 'moderator', 'reviewer', 'editor', 'admin', 'owner'));
ALTER TABLE users ALTER COLUMN role SET DEFAULT 'learner';

-- New audit action for the role-assign endpoint.
ALTER TABLE question_audit_log DROP CONSTRAINT IF EXISTS question_audit_log_action_check;
ALTER TABLE question_audit_log ADD CONSTRAINT question_audit_log_action_check
  CHECK (action = ANY (ARRAY[
    'correction'::text, 'report_status'::text, 'comment_pinned'::text,
    'comment_deleted'::text, 'role_assigned'::text
  ]));

COMMIT;
